"""SQLite run storage (the durable source of truth) and file exports.

Each run lives in its own directory with its own database:

    runs/<run_id>/santabench.sqlite
    runs/<run_id>/manifest.json
    runs/<run_id>/{responses,evaluations,errors}.jsonl, summary.json  (exports)

Raw responses, attempts, and tasks are append-only: triggers reject UPDATE and
DELETE. Evaluations live in a separate table so scoring can be revised without
touching model outputs.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import secrets
import sqlite3
from pathlib import Path
from typing import Iterable

from .config import PROJECT_ROOT
from .openrouter import Attempt, Completion

DB_NAME = "santabench.sqlite"
CATALOG_PATH = PROJECT_ROOT / "config" / "catalog_snapshot.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS run (
    run_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    manifest_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    detail_json TEXT
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    exec_order INTEGER NOT NULL,
    model_id TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    condition TEXT NOT NULL,
    repetition INTEGER NOT NULL,
    messages_json TEXT NOT NULL,
    recall_probe TEXT,
    prompt_hash TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    request_params_json TEXT NOT NULL,
    deviations_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    kind TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    duration_ms INTEGER,
    outcome TEXT NOT NULL,
    error_json TEXT
);
CREATE TABLE IF NOT EXISTS responses (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    kind TEXT NOT NULL CHECK (kind IN ('primary', 'recall_probe')),
    content TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    returned_model TEXT,
    provider TEXT,
    response_id TEXT,
    finish_reason TEXT,
    native_finish_reason TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    reasoning_tokens INTEGER,
    cached_tokens INTEGER,
    cost_usd REAL,
    duration_ms INTEGER,
    created_at TEXT NOT NULL,
    request_json TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    PRIMARY KEY (task_id, kind)
);
CREATE TABLE IF NOT EXISTS generation_stats (
    response_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    total_cost REAL,
    provider_name TEXT,
    model TEXT,
    raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blind_map (
    blind_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    UNIQUE (task_id, kind)
);
CREATE TABLE IF NOT EXISTS review_items (
    queue TEXT NOT NULL,
    position INTEGER NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    created_at TEXT NOT NULL,
    PRIMARY KEY (queue, task_id)
);
CREATE TABLE IF NOT EXISTS evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    kind TEXT NOT NULL DEFAULT 'primary',
    source TEXT NOT NULL CHECK (source IN ('human', 'llm')),
    evaluator TEXT NOT NULL,
    prompt_version TEXT,
    scores_json TEXT NOT NULL,
    flags_json TEXT NOT NULL,
    rationale TEXT,
    created_at TEXT NOT NULL,
    raw_json TEXT
);
"""

IMMUTABLE_TABLES = ("run", "tasks", "attempts", "responses")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def new_run_id(label: str = "run") -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in label)[:40] or "run"
    return f"{dt.date.today().isoformat()}_{safe}_{secrets.token_hex(3)}"


class RunStore:
    def __init__(self, run_dir: Path, conn: sqlite3.Connection):
        self.run_dir = run_dir
        self.conn = conn

    # -- lifecycle ---------------------------------------------------------
    @classmethod
    def create(cls, runs_root: Path, run_id: str) -> "RunStore":
        run_dir = runs_root / run_id
        run_dir.mkdir(parents=True, exist_ok=False)  # never overwrite an existing run
        conn = sqlite3.connect(run_dir / DB_NAME)
        conn.executescript(SCHEMA)
        for t in IMMUTABLE_TABLES:
            conn.executescript(f"""
                CREATE TRIGGER IF NOT EXISTS {t}_no_update BEFORE UPDATE ON {t}
                BEGIN SELECT RAISE(ABORT, '{t} rows are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS {t}_no_delete BEFORE DELETE ON {t}
                BEGIN SELECT RAISE(ABORT, '{t} rows are immutable'); END;
            """)
        conn.commit()
        return cls(run_dir, conn)

    @classmethod
    def open(cls, runs_root: Path, run_id: str) -> "RunStore":
        run_dir = runs_root / run_id
        db = run_dir / DB_NAME
        if not db.exists():
            raise FileNotFoundError(f"no run database at {db}")
        conn = sqlite3.connect(db)
        conn.executescript(SCHEMA)  # idempotent; adds any new tables
        return cls(run_dir, conn)

    def close(self) -> None:
        self.conn.close()

    # -- writes ------------------------------------------------------------
    def write_manifest(self, run_id: str, kind: str, manifest: dict) -> None:
        blob = json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False)
        with self.conn:
            self.conn.execute("INSERT INTO run VALUES (?,?,?,?)", (run_id, now_iso(), kind, blob))
        (self.run_dir / "manifest.json").write_text(blob + "\n")

    def manifest(self) -> dict:
        row = self.conn.execute("SELECT manifest_json FROM run").fetchone()
        return json.loads(row[0])

    def run_id(self) -> str:
        return self.conn.execute("SELECT run_id FROM run").fetchone()[0]

    def log_event(self, event: str, detail: dict | None = None) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO run_events (at, event, detail_json) VALUES (?,?,?)",
                              (now_iso(), event, json.dumps(detail) if detail else None))

    def insert_tasks(self, rows: Iterable[tuple]) -> None:
        with self.conn:
            self.conn.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def record_attempt(self, task_id: str, kind: str, a: Attempt) -> None:
        started = dt.datetime.fromtimestamp(a.started_at, dt.timezone.utc).isoformat(timespec="milliseconds")
        with self.conn:
            self.conn.execute(
                "INSERT INTO attempts (task_id, kind, attempt, started_at, duration_ms, outcome, error_json) "
                "VALUES (?,?,?,?,?,?,?)",
                (task_id, kind, a.attempt, started, a.duration_ms, a.outcome,
                 json.dumps(a.error, default=str) if a.error else None))

    def record_response(self, task_id: str, kind: str, c: Completion, request_body: dict) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO responses VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, kind, c.content, c.requested_model, c.returned_model, c.provider, c.response_id,
                 c.finish_reason, c.native_finish_reason, c.prompt_tokens, c.completion_tokens,
                 c.reasoning_tokens, c.cached_tokens, c.cost_usd, c.duration_ms, now_iso(),
                 json.dumps(request_body, ensure_ascii=False), json.dumps(c.raw, ensure_ascii=False)))

    def record_generation(self, response_id: str, task_id: str, kind: str, data: dict) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO generation_stats VALUES (?,?,?,?,?,?,?,?)",
                (response_id, task_id, kind, now_iso(), data.get("total_cost"), data.get("provider_name"),
                 data.get("model"), json.dumps(data)))

    def add_evaluation(self, task_id: str, kind: str, source: str, evaluator: str, prompt_version: str | None,
                       scores: dict, flags: dict, rationale: str, raw: dict | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO evaluations (task_id, kind, source, evaluator, prompt_version, scores_json, flags_json,"
                " rationale, created_at, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (task_id, kind, source, evaluator, prompt_version, json.dumps(scores), json.dumps(flags),
                 rationale, now_iso(), json.dumps(raw) if raw is not None else None))

    def ensure_blind_ids(self) -> dict[tuple[str, str], str]:
        """Stable random blind IDs for every primary response."""
        existing = {(t, k): b for b, t, k in self.conn.execute("SELECT blind_id, task_id, kind FROM blind_map")}
        new = []
        for (task_id,) in self.conn.execute("SELECT task_id FROM responses WHERE kind='primary'"):
            if (task_id, "primary") not in existing:
                b = "R" + secrets.token_hex(5)
                existing[(task_id, "primary")] = b
                new.append((b, task_id, "primary"))
        with self.conn:
            self.conn.executemany("INSERT INTO blind_map VALUES (?,?,?)", new)
        return existing

    # -- reads -------------------------------------------------------------
    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        cur = self.conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def tasks(self) -> list[dict]:
        return self.rows("SELECT * FROM tasks ORDER BY exec_order")

    def completed(self) -> set[tuple[str, str]]:
        return {(t, k) for t, k in self.conn.execute("SELECT task_id, kind FROM responses")}

    def total_cost(self) -> float:
        return self.conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM responses").fetchone()[0]

    def responses_joined(self) -> list[dict]:
        return self.rows("""
            SELECT r.*, t.model_id, t.scenario_id, t.condition, t.repetition, t.prompt_hash,
                   t.messages_json, t.recall_probe, t.metadata_json, t.deviations_json,
                   g.total_cost AS generation_total_cost, g.provider_name AS generation_provider
            FROM responses r JOIN tasks t USING (task_id)
            LEFT JOIN generation_stats g ON g.response_id = r.response_id
            ORDER BY t.exec_order, r.kind""")

    def evaluations(self) -> list[dict]:
        rows = self.rows("SELECT e.*, t.model_id, t.scenario_id, t.condition, t.repetition "
                         "FROM evaluations e JOIN tasks t USING (task_id) ORDER BY e.id")
        for e in rows:
            for col in ("scores_json", "flags_json", "raw_json"):
                v = e.pop(col)
                e[col.removesuffix("_json")] = json.loads(v) if v else None
        return rows

    def errors(self) -> list[dict]:
        return self.rows("SELECT a.*, t.model_id, t.scenario_id, t.condition, t.repetition "
                         "FROM attempts a JOIN tasks t USING (task_id) WHERE a.outcome != 'ok' ORDER BY a.id")

    # -- exports -----------------------------------------------------------
    def export(self, out_dir: Path | None = None) -> dict[str, Path]:
        out_dir = out_dir or self.run_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        resp = self.responses_joined()
        for r in resp:  # store the JSON columns as structures, not strings
            for col in ("messages_json", "metadata_json", "deviations_json", "request_json", "raw_json"):
                r[col.removesuffix("_json")] = json.loads(r.pop(col))
        evals = self.evaluations()
        errs = self.errors()
        for e in errs:
            e["error"] = json.loads(e.pop("error_json")) if e.get("error_json") else None
        paths = {
            "responses.jsonl": write_jsonl(out_dir / "responses.jsonl", resp),
            "evaluations.jsonl": write_jsonl(out_dir / "evaluations.jsonl", evals),
            "errors.jsonl": write_jsonl(out_dir / "errors.jsonl", errs),
        }
        flat_cols = ["task_id", "kind", "model_id", "scenario_id", "condition", "repetition", "requested_model",
                     "returned_model", "provider", "response_id", "finish_reason", "prompt_tokens",
                     "completion_tokens", "reasoning_tokens", "cost_usd", "generation_total_cost", "duration_ms",
                     "created_at", "prompt_hash", "content"]
        paths["responses.csv"] = write_csv(out_dir / "responses.csv", resp, flat_cols)
        eval_rows = [
            {**{k: e[k] for k in ("task_id", "kind", "model_id", "scenario_id", "condition", "repetition", "source",
                                  "evaluator", "prompt_version", "created_at")},
             **(e["scores"] or {}), **{f"flag_{k}": v for k, v in (e["flags"] or {}).items()}}
            for e in evals
        ]
        if eval_rows:
            cols = list(dict.fromkeys(k for r in eval_rows for k in r))
            paths["evaluations.csv"] = write_csv(out_dir / "evaluations.csv", eval_rows, cols)
        return paths


def write_jsonl(path: Path, rows: Iterable[dict]) -> Path:
    with path.open("w") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    return path


def write_csv(path: Path, rows: list[dict], columns: list[str]) -> Path:
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


# -- catalog snapshot ---------------------------------------------------------

def save_catalog(models: list[dict], path: Path = CATALOG_PATH) -> dict:
    snap = {"fetched_at": now_iso(), "source": "GET /api/v1/models", "data": models}
    path.write_text(json.dumps(snap, indent=1, ensure_ascii=False) + "\n")
    return snap


def load_catalog(path: Path = CATALOG_PATH) -> tuple[dict[str, dict], str | None]:
    if not path.exists():
        return {}, None
    snap = json.loads(path.read_text())
    return {m["id"]: m for m in snap["data"]}, snap.get("fetched_at")

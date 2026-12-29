"""Synthetic operations domain used by the demo, MCP servers, tests and offline evals.

Everything in this module is fabricated. It deliberately mirrors the shape of an
incident-triage workload without using any employer data, prompts or interfaces.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .schemas import ToolSpec
from .tools import ToolDefinition, ToolOutcome


class DemoError(ValueError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat()


class DemoStore:
    """A small SQLite-backed simulation of a job-control plane."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def _connection(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    last_error TEXT,
                    retryable INTEGER NOT NULL,
                    retries INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS job_logs (
                    job_id TEXT NOT NULL,
                    line_no INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    PRIMARY KEY (job_id, line_no)
                );
                CREATE TABLE IF NOT EXISTS metrics (
                    job_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    value REAL NOT NULL,
                    PRIMARY KEY (job_id, name)
                );
                CREATE TABLE IF NOT EXISTS runbooks (
                    doc_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    section TEXT NOT NULL,
                    title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    PRIMARY KEY (doc_id, version, section)
                );
                CREATE TABLE IF NOT EXISTS operations (
                    idempotency_key TEXT PRIMARY KEY,
                    tool TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
            self._seed(conn)
        finally:
            conn.close()

    def _seed(self, conn: sqlite3.Connection) -> None:
        now = _now()
        conn.execute(
            "INSERT OR IGNORE INTO jobs(job_id,status,last_error,retryable,retries,updated_at) "
            "VALUES (?,?,?,?,?,?)",
            ("job-1001", "failed", "checkpoint checksum mismatch for shard 7", 1, 0, now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO jobs(job_id,status,last_error,retryable,retries,updated_at) "
            "VALUES (?,?,?,?,?,?)",
            ("job-1002", "completed", None, 0, 0, now),
        )
        existing_logs = conn.execute(
            "SELECT COUNT(*) FROM job_logs WHERE job_id = ?", ("job-1001",)
        ).fetchone()[0]
        if not existing_logs:
            rows: list[tuple[str, int, str]] = []
            for line_no in range(1, 241):
                if line_no == 214:
                    text = "ERROR checkpoint checksum mismatch for shard 7"
                elif line_no == 215:
                    text = "INFO integrity check failed before requeue"
                elif line_no == 216:
                    text = "WARN automatic retry skipped pending operator action"
                else:
                    text = f"INFO heartbeat shard={line_no % 8} ok"
                rows.append(("job-1001", line_no, text))
            conn.executemany(
                "INSERT OR IGNORE INTO job_logs(job_id,line_no,text) VALUES (?,?,?)", rows
            )
        conn.executemany(
            "INSERT OR IGNORE INTO metrics(job_id,name,value) VALUES (?,?,?)",
            [
                ("job-1001", "checkpoint_validation_errors", 3.0),
                ("job-1001", "last_retry_success_rate", 0.62),
                ("job-1001", "queue_latency_p95_ms", 1800.0),
            ],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO runbooks(doc_id,version,section,title,text) VALUES (?,?,?,?,?)",
            [
                (
                    "RB-100",
                    "2.1",
                    "3.2",
                    "Retrying a failed inference job",
                    "Before retrying a failed job, confirm that the job is retryable and that the "
                    "latest error is a checkpoint checksum mismatch. The retry action clears the "
                    "failed checkpoint cache, requeues the job and increments its retry counter.",
                ),
                (
                    "RB-100",
                    "2.1",
                    "4.1",
                    "Reading failure logs",
                    "Use the job id to search logs. Cite the exact log line and the input "
                    "revision used for the diagnosis. Never infer an error code that is absent "
                    "from the retrieved lines.",
                ),
                (
                    "RB-200",
                    "1.0",
                    "2.4",
                    "Queue latency investigation",
                    "Raise a capacity investigation when queue latency p95 exceeds the SLO for "
                    "three consecutive windows. Check the job status before assuming saturation.",
                ),
            ],
        )
        conn.commit()

    def job_status(self, job_id: str) -> dict[str, Any]:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise DemoError(f"job not found: {job_id}")
        return {
            "job_id": row["job_id"],
            "status": row["status"],
            "last_error": row["last_error"],
            "retryable": bool(row["retryable"]),
            "retries": row["retries"],
            "updated_at": row["updated_at"],
        }

    def logs_search(self, job_id: str, pattern: str = "") -> dict[str, Any]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT line_no, text FROM job_logs WHERE job_id = ? ORDER BY line_no",
                (job_id,),
            ).fetchall()
        if not rows:
            if conn and self._job_exists(job_id):
                return {"job_id": job_id, "pattern": pattern, "matches": [], "context": []}
            raise DemoError(f"job not found: {job_id}")
        needle = pattern.lower()
        context = [{"line": row["line_no"], "text": row["text"]} for row in rows]
        matches = [item for item in context if needle in item["text"].lower()]
        return {
            "job_id": job_id,
            "pattern": pattern,
            "total_matches": len(matches),
            "matches": matches[:20],
            "context": context,
        }

    def _job_exists(self, job_id: str) -> bool:
        with self._connection() as conn:
            return (
                conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                is not None
            )

    def metrics(self, job_id: str) -> dict[str, Any]:
        with self._connection() as conn:
            job = conn.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job is None:
                raise DemoError(f"job not found: {job_id}")
            rows = conn.execute(
                "SELECT name, value FROM metrics WHERE job_id = ? ORDER BY name", (job_id,)
            ).fetchall()
        return {"job_id": job_id, "metrics": {row["name"]: row["value"] for row in rows}}

    def runbook_lookup(self, query: str) -> dict[str, Any]:
        tokens = [item.lower() for item in query.replace(",", " ").split() if item.strip()]
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM runbooks ORDER BY doc_id, version, section"
            ).fetchall()
        scored: list[tuple[int, sqlite3.Row]] = []
        for row in rows:
            haystack = f"{row['title']} {row['text']}".lower()
            score = sum(1 for token in tokens if token in haystack)
            if score:
                scored.append((score, row))
        if not scored:
            scored = [(0, row) for row in rows[:2]]
        scored.sort(key=lambda item: (-item[0], item[1]["doc_id"], item[1]["section"]))
        documents = [
            {
                "doc_id": row["doc_id"],
                "version": row["version"],
                "section": row["section"],
                "title": row["title"],
                "text": row["text"],
            }
            for _score, row in scored[:3]
        ]
        return {"query": query, "documents": documents}

    def retry_job(self, job_id: str, idempotency_key: str) -> dict[str, Any]:
        if not idempotency_key:
            raise DemoError("idempotency_key is required")
        with self._connection(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM operations WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                if existing["tool"] != "change_retry_job" or existing["target_id"] != job_id:
                    raise DemoError("idempotency key was already used for a different action")
                if existing["status"] != "succeeded":
                    raise DemoError(f"existing operation is {existing['status']}")
                return json.loads(existing["result_json"])
            job = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job is None:
                raise DemoError(f"job not found: {job_id}")
            if not job["retryable"] or job["status"] != "failed":
                raise DemoError(
                    f"job {job_id} is not retryable in status {job['status']}; "
                    "consult the job status and runbook"
                )
            result = {
                "operation_id": idempotency_key,
                "job_id": job_id,
                "status": "queued",
                "retries": int(job["retries"]) + 1,
                "message": "job requeued after checkpoint cache reset",
            }
            conn.execute(
                "UPDATE jobs SET status = ?, retries = ?, last_error = NULL, updated_at = ? "
                "WHERE job_id = ?",
                ("queued", result["retries"], _now(), job_id),
            )
            conn.execute(
                "INSERT INTO operations(idempotency_key,tool,target_id,status,result_json,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    idempotency_key,
                    "change_retry_job",
                    job_id,
                    "succeeded",
                    json.dumps(result, ensure_ascii=False),
                    _now(),
                ),
            )
            return result

    def operation_status(self, idempotency_key: str) -> dict[str, Any]:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM operations WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        if row is None:
            return {"state": "not_found", "result": None}
        state = "succeeded" if row["status"] == "succeeded" else "unknown"
        return {"state": state, "result": json.loads(row["result_json"])}


OPS_JOB_STATUS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"job_id": {"type": "string"}},
    "required": ["job_id"],
    "additionalProperties": False,
}
OPS_LOGS_SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "job_id": {"type": "string"},
        "pattern": {"type": "string", "default": ""},
    },
    "required": ["job_id"],
    "additionalProperties": False,
}
OPS_METRICS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"job_id": {"type": "string"}},
    "required": ["job_id"],
    "additionalProperties": False,
}
OPS_RUNBOOK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"query": {"type": "string"}},
    "required": ["query"],
    "additionalProperties": False,
}
CHANGE_RETRY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "job_id": {"type": "string"},
        "idempotency_key": {"type": "string"},
    },
    "required": ["job_id", "idempotency_key"],
    "additionalProperties": False,
}
CHANGE_STATUS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"idempotency_key": {"type": "string"}},
    "required": ["idempotency_key"],
    "additionalProperties": False,
}


DEMO_TOOLS: list[ToolDefinition] = [
    ToolDefinition(
        name="ops_job_status",
        description="Read the current state, retryability and last error of a job.",
        input_schema=OPS_JOB_STATUS_SCHEMA,
    ),
    ToolDefinition(
        name="ops_logs_search",
        description=(
            "Search a job's synthetic logs. Returns matching lines with their original line "
            "numbers plus a large context blob stored as an artifact."
        ),
        input_schema=OPS_LOGS_SEARCH_SCHEMA,
    ),
    ToolDefinition(
        name="ops_metrics",
        description="Read recorded operational metrics for a job.",
        input_schema=OPS_METRICS_SCHEMA,
    ),
    ToolDefinition(
        name="ops_runbook_lookup",
        description="Look up versioned operational runbooks relevant to a query.",
        input_schema=OPS_RUNBOOK_SCHEMA,
    ),
    ToolDefinition(
        name="change_retry_job",
        description=(
            "Write action: requeue a failed, retryable job after resetting its checkpoint cache. "
            "Requires approval. The harness supplies the idempotency key."
        ),
        input_schema=CHANGE_RETRY_SCHEMA,
    ),
    ToolDefinition(
        name="change_operation_status",
        description="Internal reconciliation lookup by idempotency key. Never exposed to a model.",
        input_schema=CHANGE_STATUS_SCHEMA,
    ),
]


DEMO_CATALOG: list[ToolSpec] = [
    ToolSpec(
        name="ops_job_status",
        description="Read job status.",
        input_schema=OPS_JOB_STATUS_SCHEMA,
        effect="read",
    ),
    ToolSpec(
        name="ops_logs_search",
        description="Search job logs.",
        input_schema=OPS_LOGS_SEARCH_SCHEMA,
        effect="read",
    ),
    ToolSpec(
        name="ops_metrics",
        description="Read job metrics.",
        input_schema=OPS_METRICS_SCHEMA,
        effect="read",
    ),
    ToolSpec(
        name="ops_runbook_lookup",
        description="Look up runbooks.",
        input_schema=OPS_RUNBOOK_SCHEMA,
        effect="read",
    ),
    ToolSpec(
        name="change_retry_job",
        description="Retry a failed job.",
        input_schema=CHANGE_RETRY_SCHEMA,
        effect="write",
        idempotent=True,
        reconcile_tool="change_operation_status",
        inject_args=["idempotency_key"],
    ),
    ToolSpec(
        name="change_operation_status",
        description="Reconcile an operation by idempotency key.",
        input_schema=CHANGE_STATUS_SCHEMA,
        effect="read",
        exposed=False,
    ),
]


class DemoToolBackend:
    """In-process implementation of the same tool contracts used by the MCP servers."""

    def __init__(self, store: DemoStore, *, lose_next_retry_response: bool = False) -> None:
        self.store = store
        self.lose_next_retry_response = lose_next_retry_response
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def list_tools(self) -> list[ToolDefinition]:
        return list(DEMO_TOOLS)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        self.calls.append((name, dict(arguments)))
        try:
            if name == "ops_job_status":
                return ToolOutcome(ok=True, result=self.store.job_status(arguments["job_id"]))
            if name == "ops_logs_search":
                return ToolOutcome(
                    ok=True,
                    result=self.store.logs_search(
                        arguments["job_id"], arguments.get("pattern", "")
                    ),
                )
            if name == "ops_metrics":
                return ToolOutcome(ok=True, result=self.store.metrics(arguments["job_id"]))
            if name == "ops_runbook_lookup":
                return ToolOutcome(ok=True, result=self.store.runbook_lookup(arguments["query"]))
            if name == "change_retry_job":
                result = self.store.retry_job(arguments["job_id"], arguments["idempotency_key"])
                if self.lose_next_retry_response:
                    self.lose_next_retry_response = False
                    raise ConnectionError("simulated lost response after write took effect")
                return ToolOutcome(ok=True, result=result)
            if name == "change_operation_status":
                return ToolOutcome(
                    ok=True,
                    result=self.store.operation_status(arguments["idempotency_key"]),
                )
        except (DemoError, KeyError, sqlite3.Error) as exc:
            return ToolOutcome(ok=False, error=str(exc), code="tool_error")
        return ToolOutcome(ok=False, error=f"unknown tool: {name}", code="not_found")


def make_demo_backend(store_path: str | Path) -> DemoToolBackend:
    return DemoToolBackend(DemoStore(store_path))

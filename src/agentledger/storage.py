"""SQLite schema, migrations and the content-addressed artifact store."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import (
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


metadata = MetaData()

runs = Table(
    "runs",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("status", String(32), nullable=False),
    Column("profile_id", String(128), nullable=False),
    Column("profile_version", String(128), nullable=False),
    Column("profile_json", Text, nullable=False),
    Column("input_json", Text, nullable=False),
    Column("input_revision", Integer, nullable=False, default=1),
    Column("messages_json", Text, nullable=False),
    Column("last_announced_revision", Integer, nullable=False, default=1),
    Column("lease_owner", String(128), nullable=True),
    Column("lease_expires_at", Float, nullable=True),
    Column("lease_epoch", Integer, nullable=False, default=0),
    Column("model_calls", Integer, nullable=False, default=0),
    Column("tool_calls", Integer, nullable=False, default=0),
    Column("invalid_final_attempts", Integer, nullable=False, default=0),
    Column("final_report_json", Text, nullable=True),
    Column("error", Text, nullable=True),
    Column("pending_input_request_json", Text, nullable=True),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
)
Index("ix_runs_status", runs.c.status)

events = Table(
    "events",
    metadata,
    Column("run_id", String(64), primary_key=True),
    Column("seq", Integer, primary_key=True),
    Column("type", String(64), nullable=False),
    Column("payload_json", Text, nullable=False),
    Column("created_at", String(64), nullable=False),
)

actions = Table(
    "actions",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("run_id", String(64), nullable=False),
    Column("tool_call_id", String(128), nullable=False),
    Column("tool_name", String(128), nullable=False),
    Column("effect", String(16), nullable=False),
    Column("args_json", Text, nullable=False),
    Column("args_hash", String(64), nullable=False),
    Column("contract_hash", String(64), nullable=False),
    Column("status", String(32), nullable=False),
    Column("idempotency_key", String(256), nullable=True),
    Column("rationale", Text, nullable=True),
    Column("revision", Integer, nullable=False),
    Column("attempts", Integer, nullable=False, default=0),
    Column("error", Text, nullable=True),
    Column("evidence_id", String(128), nullable=True),
    Column("artifact_id", String(64), nullable=True),
    Column("resolution", String(16), nullable=True),
    Column("resolution_json", Text, nullable=True),
    Column("decided_by", String(128), nullable=True),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
    UniqueConstraint("run_id", "tool_call_id", name="uq_actions_run_call"),
)
Index("ix_actions_run_status", actions.c.run_id, actions.c.status)

artifacts = Table(
    "artifacts",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("run_id", String(64), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("size", Integer, nullable=False),
    Column("content_type", String(128), nullable=False),
    Column("source", String(128), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("created_at", String(64), nullable=False),
)
Index("ix_artifacts_run", artifacts.c.run_id)

evidences = Table(
    "evidences",
    metadata,
    Column("run_id", String(64), nullable=False, primary_key=True),
    Column("id", String(128), nullable=False, primary_key=True),
    Column("artifact_id", String(64), nullable=False),
    Column("artifact_sha256", String(64), nullable=False),
    Column("pointer", String(512), nullable=True),
    Column("revision", Integer, nullable=False),
    Column("tool_call_id", String(128), nullable=False),
    Column("created_at", String(64), nullable=False),
)
Index("ix_evidences_run", evidences.c.run_id)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class Database:
    """Owns the SQLAlchemy engine and applies the packaged migrations."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.url = f"sqlite+pysqlite:///{self.path.as_posix()}"
        self.engine: Engine = create_engine(
            self.url,
            connect_args={"check_same_thread": False, "timeout": 30},
            poolclass=NullPool,
        )

        @event.listens_for(self.engine, "connect")
        def _sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    def initialize(self) -> None:
        migrations = Path(__file__).resolve().parent / "migrations"
        config = Config()
        config.set_main_option("script_location", str(migrations))
        config.set_main_option("sqlalchemy.url", self.url.replace("%", "%%"))
        command.upgrade(config, "head")

    def dispose(self) -> None:
        self.engine.dispose()


class ArtifactStore:
    """Content-addressed local blob storage.

    Blobs are immutable. Metadata and ownership live in the ledger. A crash after
    writing a blob and before committing its metadata leaves an unreachable blob,
    never an event pointing at a missing one.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).resolve()
        self.objects = self.root / "objects"
        self.objects.mkdir(parents=True, exist_ok=True)

    def _path(self, sha256: str) -> Path:
        if len(sha256) != 64 or any(ch not in "0123456789abcdef" for ch in sha256):
            raise ValueError("invalid content hash")
        return self.objects / sha256[:2] / sha256

    def put_bytes(self, data: bytes) -> tuple[str, int]:
        digest = hashlib.sha256(data).hexdigest()
        target = self._path(digest)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".blob-", dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, target)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
        return digest, len(data)

    def put_json(self, value: Any) -> tuple[str, int, str]:
        text = canonical_json(value)
        digest, size = self.put_bytes(text.encode("utf-8"))
        return digest, size, text

    def get_bytes(self, sha256: str) -> bytes:
        target = self._path(sha256)
        return target.read_bytes()

    def get_json(self, sha256: str) -> Any:
        return json.loads(self.get_bytes(sha256).decode("utf-8"))

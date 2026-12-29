"""Event ledger, transactions and the operations exposed to the API and worker."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.engine import Connection

from .prompts import initial_messages
from .schemas import TERMINAL_STATES, AgentProfile
from .storage import (
    ArtifactStore,
    Database,
    actions,
    artifacts,
    canonical_json,
    events,
    evidences,
    runs,
    utc_now,
)


class LedgerError(Exception):
    pass


class NotFoundError(LedgerError):
    pass


class ConflictError(LedgerError):
    pass


class LeaseLostError(LedgerError):
    pass


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def args_hash(args: dict[str, Any]) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(args).encode("utf-8")).hexdigest()


def evidence_id_for_call(tool_call_id: str, existing: set[str] | None = None) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in tool_call_id)
    base = f"ev_{safe}"
    existing = existing or set()
    if base not in existing:
        return base
    suffix = 2
    while f"{base}_{suffix}" in existing:
        suffix += 1
    return f"{base}_{suffix}"


def _loads(value: str | None, fallback: Any = None) -> Any:
    if value is None:
        return fallback
    return json.loads(value)


@dataclass
class RunRecord:
    id: str
    status: str
    profile: AgentProfile
    input: dict[str, Any]
    input_revision: int
    messages: list[dict[str, Any]]
    last_announced_revision: int
    lease_owner: str | None
    lease_expires_at: float | None
    lease_epoch: int
    model_calls: int
    tool_calls: int
    invalid_final_attempts: int
    final_report: dict[str, Any] | None
    error: str | None
    pending_input_request: dict[str, Any] | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> RunRecord:
        return cls(
            id=row["id"],
            status=row["status"],
            profile=AgentProfile.model_validate(_loads(row["profile_json"])),
            input=_loads(row["input_json"], {}),
            input_revision=row["input_revision"],
            messages=_loads(row["messages_json"], []),
            last_announced_revision=row["last_announced_revision"],
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            lease_epoch=row["lease_epoch"],
            model_calls=row["model_calls"],
            tool_calls=row["tool_calls"],
            invalid_final_attempts=row["invalid_final_attempts"],
            final_report=_loads(row["final_report_json"]),
            error=row["error"],
            pending_input_request=_loads(row["pending_input_request_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def row_values(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "profile_id": self.profile.id,
            "profile_version": self.profile.version,
            "profile_json": canonical_json(self.profile.model_dump(mode="json")),
            "input_json": canonical_json(self.input),
            "input_revision": self.input_revision,
            "messages_json": canonical_json(self.messages),
            "last_announced_revision": self.last_announced_revision,
            "lease_owner": self.lease_owner,
            "lease_expires_at": self.lease_expires_at,
            "lease_epoch": self.lease_epoch,
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "invalid_final_attempts": self.invalid_final_attempts,
            "final_report_json": (
                canonical_json(self.final_report) if self.final_report is not None else None
            ),
            "error": self.error,
            "pending_input_request_json": (
                canonical_json(self.pending_input_request)
                if self.pending_input_request is not None
                else None
            ),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class ActionRecord:
    id: str
    run_id: str
    tool_call_id: str
    tool_name: str
    effect: str
    args: dict[str, Any]
    args_hash: str
    contract_hash: str
    status: str
    idempotency_key: str | None
    rationale: str | None
    revision: int
    attempts: int
    error: str | None
    evidence_id: str | None
    artifact_id: str | None
    resolution: str | None
    resolution_json: Any
    decided_by: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> ActionRecord:
        return cls(
            id=row["id"],
            run_id=row["run_id"],
            tool_call_id=row["tool_call_id"],
            tool_name=row["tool_name"],
            effect=row["effect"],
            args=_loads(row["args_json"], {}),
            args_hash=row["args_hash"],
            contract_hash=row["contract_hash"],
            status=row["status"],
            idempotency_key=row["idempotency_key"],
            rationale=row["rationale"],
            revision=row["revision"],
            attempts=row["attempts"],
            error=row["error"],
            evidence_id=row["evidence_id"],
            artifact_id=row["artifact_id"],
            resolution=row["resolution"],
            resolution_json=_loads(row["resolution_json"]),
            decided_by=row["decided_by"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def row_values(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "effect": self.effect,
            "args_json": canonical_json(self.args),
            "args_hash": self.args_hash,
            "contract_hash": self.contract_hash,
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "rationale": self.rationale,
            "revision": self.revision,
            "attempts": self.attempts,
            "error": self.error,
            "evidence_id": self.evidence_id,
            "artifact_id": self.artifact_id,
            "resolution": self.resolution,
            "resolution_json": (
                canonical_json(self.resolution_json) if self.resolution_json is not None else None
            ),
            "decided_by": self.decided_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class EventRecord:
    run_id: str
    seq: int
    type: str
    payload: dict[str, Any]
    created_at: str


@dataclass
class EvidenceRecord:
    run_id: str
    id: str
    artifact_id: str
    artifact_sha256: str
    pointer: str | None
    revision: int
    tool_call_id: str
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> EvidenceRecord:
        return cls(
            run_id=row["run_id"],
            id=row["id"],
            artifact_id=row["artifact_id"],
            artifact_sha256=row["artifact_sha256"],
            pointer=row["pointer"],
            revision=row["revision"],
            tool_call_id=row["tool_call_id"],
            created_at=row["created_at"],
        )


@dataclass
class ArtifactRecord:
    id: str
    run_id: str
    sha256: str
    size: int
    content_type: str
    source: str
    revision: int
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> ArtifactRecord:
        return cls(
            id=row["id"],
            run_id=row["run_id"],
            sha256=row["sha256"],
            size=row["size"],
            content_type=row["content_type"],
            source=row["source"],
            revision=row["revision"],
            created_at=row["created_at"],
        )


@dataclass
class RunCursor:
    """Mutable run state inside a transaction."""

    run: RunRecord
    conn: Connection
    _next_seq: int | None = None
    _actions: dict[str, ActionRecord] = field(default_factory=dict)
    _actions_by_call: dict[str, ActionRecord] = field(default_factory=dict)
    _new_action_ids: set[str] = field(default_factory=set)

    def _is_new_seq_loaded(self) -> None:
        if self._next_seq is None:
            value = self.conn.execute(
                select(func.coalesce(func.max(events.c.seq), 0)).where(
                    events.c.run_id == self.run.id
                )
            ).scalar_one()
            self._next_seq = int(value)

    def emit(self, event_type: str, payload: dict[str, Any] | None = None) -> int:
        self._is_new_seq_loaded()
        assert self._next_seq is not None
        self._next_seq += 1
        self.conn.execute(
            events.insert().values(
                run_id=self.run.id,
                seq=self._next_seq,
                type=event_type,
                payload_json=canonical_json(payload or {}),
                created_at=utc_now(),
            )
        )
        return self._next_seq

    def append_assistant(
        self,
        content: str | None,
        tool_calls: list[dict[str, Any]],
        turn_revision: int,
        usage: dict[str, int] | None = None,
        finish_reason: str | None = None,
    ) -> None:
        message: dict[str, Any] = {
            "role": "assistant",
            "content": content,
            "_turn_revision": turn_revision,
        }
        if tool_calls:
            message["tool_calls"] = tool_calls
        self.run.messages.append(message)
        self.emit(
            "model_responded",
            {
                "message": message,
                "usage": usage or {},
                "finish_reason": finish_reason,
            },
        )

    def append_tool_result(
        self,
        tool_call_id: str,
        name: str,
        content: str,
        **extra: Any,
    ) -> None:
        message = {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "name": name,
            "content": content,
        }
        self.run.messages.append(message)
        self.emit("tool_result", {"message": message, **extra})

    def append_user_message(self, content: str) -> None:
        message = {"role": "user", "content": content}
        self.run.messages.append(message)
        self.emit("user_message", {"message": message})

    def get_action(self, action_id: str) -> ActionRecord | None:
        if action_id in self._actions:
            return self._actions[action_id]
        row = (
            self.conn.execute(
                select(actions).where(
                    and_(actions.c.id == action_id, actions.c.run_id == self.run.id)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        action = ActionRecord.from_row(row)
        self._actions[action.id] = action
        self._actions_by_call[action.tool_call_id] = action
        return action

    def get_action_by_call(self, tool_call_id: str) -> ActionRecord | None:
        if tool_call_id in self._actions_by_call:
            return self._actions_by_call[tool_call_id]
        row = (
            self.conn.execute(
                select(actions).where(
                    and_(
                        actions.c.run_id == self.run.id,
                        actions.c.tool_call_id == tool_call_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        action = ActionRecord.from_row(row)
        self._actions[action.id] = action
        self._actions_by_call[action.tool_call_id] = action
        return action

    def list_actions(self, statuses: set[str] | None = None) -> list[ActionRecord]:
        query = select(actions).where(actions.c.run_id == self.run.id)
        if statuses:
            query = query.where(actions.c.status.in_(sorted(statuses)))
        result = []
        for row in self.conn.execute(query).mappings().all():
            action = self.get_action(row["id"])
            assert action is not None
            result.append(action)
        return result

    def add_action(self, action: ActionRecord) -> ActionRecord:
        self._actions[action.id] = action
        self._actions_by_call[action.tool_call_id] = action
        self._new_action_ids.add(action.id)
        return action

    def get_evidence(self, evidence_id: str) -> EvidenceRecord | None:
        row = (
            self.conn.execute(
                select(evidences).where(
                    and_(
                        evidences.c.run_id == self.run.id,
                        evidences.c.id == evidence_id,
                    )
                )
            )
            .mappings()
            .first()
        )
        return EvidenceRecord.from_row(row) if row else None

    def list_evidence(self) -> list[EvidenceRecord]:
        rows = (
            self.conn.execute(select(evidences).where(evidences.c.run_id == self.run.id))
            .mappings()
            .all()
        )
        return [EvidenceRecord.from_row(row) for row in rows]

    def add_artifact(self, artifact: ArtifactRecord) -> ArtifactRecord:
        self.conn.execute(artifacts.insert().values(**artifact.__dict__))
        return artifact

    def get_artifact(self, artifact_id: str) -> ArtifactRecord | None:
        row = (
            self.conn.execute(
                select(artifacts).where(
                    and_(artifacts.c.id == artifact_id, artifacts.c.run_id == self.run.id)
                )
            )
            .mappings()
            .first()
        )
        return ArtifactRecord.from_row(row) if row else None

    def add_evidence(self, evidence: EvidenceRecord) -> EvidenceRecord:
        self.conn.execute(evidences.insert().values(**evidence.__dict__))
        return evidence

    def persist(self, now_iso: str) -> None:
        self.run.updated_at = now_iso
        self.conn.execute(
            update(runs).where(runs.c.id == self.run.id).values(**self.run.row_values())
        )
        for action in self._actions.values():
            if action.id in self._new_action_ids:
                self.conn.execute(actions.insert().values(**action.row_values()))
            else:
                self.conn.execute(
                    update(actions).where(actions.c.id == action.id).values(**action.row_values())
                )


class Ledger:
    def __init__(self, database: Database) -> None:
        self.db = database

    # -- reads -----------------------------------------------------------------
    def get_run(self, run_id: str) -> RunRecord:
        with self.db.engine.connect() as conn:
            row = conn.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
        if row is None:
            raise NotFoundError(f"run not found: {run_id}")
        return RunRecord.from_row(row)

    def list_events(self, run_id: str, after: int = 0) -> list[EventRecord]:
        self.get_run(run_id)
        with self.db.engine.connect() as conn:
            rows = (
                conn.execute(
                    select(events)
                    .where(and_(events.c.run_id == run_id, events.c.seq > after))
                    .order_by(events.c.seq)
                )
                .mappings()
                .all()
            )
        return [
            EventRecord(
                run_id=row["run_id"],
                seq=row["seq"],
                type=row["type"],
                payload=json.loads(row["payload_json"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def list_actions(self, run_id: str, statuses: set[str] | None = None) -> list[ActionRecord]:
        query = select(actions).where(actions.c.run_id == run_id).order_by(actions.c.created_at)
        if statuses:
            query = query.where(actions.c.status.in_(sorted(statuses)))
        with self.db.engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return [ActionRecord.from_row(row) for row in rows]

    def get_action(self, run_id: str, action_id: str) -> ActionRecord:
        with self.db.engine.connect() as conn:
            row = (
                conn.execute(
                    select(actions).where(
                        and_(actions.c.run_id == run_id, actions.c.id == action_id)
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise NotFoundError(f"action not found: {action_id}")
        return ActionRecord.from_row(row)

    def get_evidence(self, run_id: str, evidence_id: str) -> EvidenceRecord:
        with self.db.engine.connect() as conn:
            row = (
                conn.execute(
                    select(evidences).where(
                        and_(
                            evidences.c.run_id == run_id,
                            evidences.c.id == evidence_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise NotFoundError(f"evidence not found: {evidence_id}")
        return EvidenceRecord.from_row(row)

    def list_evidence(self, run_id: str) -> list[EvidenceRecord]:
        with self.db.engine.connect() as conn:
            rows = (
                conn.execute(
                    select(evidences)
                    .where(evidences.c.run_id == run_id)
                    .order_by(evidences.c.created_at)
                )
                .mappings()
                .all()
            )
        return [EvidenceRecord.from_row(row) for row in rows]

    def get_artifact(self, run_id: str, artifact_id: str) -> ArtifactRecord:
        with self.db.engine.connect() as conn:
            row = (
                conn.execute(
                    select(artifacts).where(
                        and_(
                            artifacts.c.run_id == run_id,
                            artifacts.c.id == artifact_id,
                        )
                    )
                )
                .mappings()
                .first()
            )
        if row is None:
            raise NotFoundError(f"artifact not found: {artifact_id}")
        return ArtifactRecord.from_row(row)

    def list_artifacts(self, run_id: str) -> list[ArtifactRecord]:
        with self.db.engine.connect() as conn:
            rows = (
                conn.execute(
                    select(artifacts)
                    .where(artifacts.c.run_id == run_id)
                    .order_by(artifacts.c.created_at)
                )
                .mappings()
                .all()
            )
        return [ArtifactRecord.from_row(row) for row in rows]

    # -- run creation ----------------------------------------------------------
    def create_run(
        self,
        profile: AgentProfile,
        input_data: dict[str, Any],
        run_id: str | None = None,
    ) -> RunRecord:
        run_id = run_id or new_id("run")
        now = utc_now()
        messages = initial_messages(profile, input_data)
        run = RunRecord(
            id=run_id,
            status="queued",
            profile=profile,
            input=input_data,
            input_revision=1,
            messages=messages,
            last_announced_revision=1,
            lease_owner=None,
            lease_expires_at=None,
            lease_epoch=0,
            model_calls=0,
            tool_calls=0,
            invalid_final_attempts=0,
            final_report=None,
            error=None,
            pending_input_request=None,
            created_at=now,
            updated_at=now,
        )
        with self.db.engine.begin() as conn:
            conn.execute(runs.insert().values(**run.row_values()))
            conn.execute(
                events.insert().values(
                    run_id=run.id,
                    seq=1,
                    type="run_created",
                    payload_json=canonical_json(
                        {
                            "input": input_data,
                            "input_revision": 1,
                            "messages": messages,
                            "profile_id": profile.id,
                            "profile_version": profile.version,
                        }
                    ),
                    created_at=now,
                )
            )
        return run

    # -- transactions ----------------------------------------------------------
    @contextmanager
    def tx(
        self,
        run_id: str,
        lease: tuple[str, int] | None = None,
    ) -> Iterator[RunCursor]:
        with self.db.engine.begin() as conn:
            row = conn.execute(select(runs).where(runs.c.id == run_id)).mappings().first()
            if row is None:
                raise NotFoundError(f"run not found: {run_id}")
            run = RunRecord.from_row(row)
            if lease is not None:
                owner, epoch = lease
                if (
                    run.status != "running"
                    or run.lease_owner != owner
                    or run.lease_epoch != epoch
                    or run.lease_expires_at is None
                    or run.lease_expires_at <= time.time()
                ):
                    raise LeaseLostError("this worker no longer owns the run")
            cursor = RunCursor(run=run, conn=conn)
            yield cursor
            cursor.persist(utc_now())

    # -- worker leasing --------------------------------------------------------
    def claim_next(self, worker_id: str, lease_seconds: float) -> RunRecord | None:
        now = time.time()
        claimable = or_(
            runs.c.status == "queued",
            and_(
                runs.c.status == "running",
                or_(runs.c.lease_expires_at.is_(None), runs.c.lease_expires_at < now),
            ),
        )
        with self.db.engine.begin() as conn:
            rows = (
                conn.execute(select(runs).where(claimable).order_by(runs.c.created_at).limit(20))
                .mappings()
                .all()
            )
            for row in rows:
                previous_status = row["status"]
                previous_epoch = row["lease_epoch"]
                result = conn.execute(
                    update(runs)
                    .where(
                        and_(
                            runs.c.id == row["id"],
                            runs.c.status == previous_status,
                            runs.c.lease_epoch == previous_epoch,
                        )
                    )
                    .values(
                        status="running",
                        lease_owner=worker_id,
                        lease_expires_at=now + lease_seconds,
                        lease_epoch=previous_epoch + 1,
                        updated_at=utc_now(),
                    )
                )
                if result.rowcount != 1:
                    continue
                seq = (
                    int(
                        conn.execute(
                            select(func.coalesce(func.max(events.c.seq), 0)).where(
                                events.c.run_id == row["id"]
                            )
                        ).scalar_one()
                    )
                    + 1
                )
                conn.execute(
                    events.insert().values(
                        run_id=row["id"],
                        seq=seq,
                        type="run_reclaimed" if previous_status == "running" else "run_claimed",
                        payload_json=canonical_json(
                            {
                                "worker_id": worker_id,
                                "previous_status": previous_status,
                                "lease_epoch": previous_epoch + 1,
                            }
                        ),
                        created_at=utc_now(),
                    )
                )
                break
            else:
                return None
        return self.get_run(row["id"])

    def heartbeat(self, run_id: str, worker_id: str, epoch: int, lease_seconds: float) -> bool:
        with self.db.engine.begin() as conn:
            result = conn.execute(
                update(runs)
                .where(
                    and_(
                        runs.c.id == run_id,
                        runs.c.status == "running",
                        runs.c.lease_owner == worker_id,
                        runs.c.lease_epoch == epoch,
                    )
                )
                .values(lease_expires_at=time.time() + lease_seconds)
            )
        return bool(result.rowcount)

    # -- operator operations ---------------------------------------------------
    def update_input(
        self,
        run_id: str,
        input_data: dict[str, Any],
        expected_revision: int,
    ) -> RunRecord:
        now = utc_now()
        with self.tx(run_id) as tx:
            run = tx.run
            if run.status in TERMINAL_STATES:
                raise ConflictError("terminal runs cannot be revised; create a new run")
            if expected_revision != run.input_revision:
                raise ConflictError(
                    f"input revision conflict: expected {expected_revision}, "
                    f"current {run.input_revision}"
                )
            old_revision = run.input_revision
            invalidated: list[str] = []
            for action in tx.list_actions({"proposed", "approved"}):
                action.status = "invalidated"
                action.updated_at = now
                invalidated.append(action.id)
                tx.emit(
                    "action_invalidated",
                    {"action_id": action.id, "reason": "input_revision_changed"},
                )
            run.input = input_data
            run.input_revision = old_revision + 1
            run.pending_input_request = None
            if run.status in {"waiting_approval", "waiting_input"}:
                run.status = "queued"
                run.lease_owner = None
                run.lease_expires_at = None
            tx.emit(
                "input_revised",
                {
                    "old_revision": old_revision,
                    "new_revision": run.input_revision,
                    "input": input_data,
                    "invalidated_actions": invalidated,
                },
            )
        return self.get_run(run_id)

    def decide_action(
        self,
        run_id: str,
        action_id: str,
        decision: str,
        actor: str = "operator",
    ) -> ActionRecord:
        if decision not in {"allow", "deny"}:
            raise ConflictError("decision must be allow or deny")
        now = utc_now()
        with self.tx(run_id) as tx:
            run = tx.run
            action = tx.get_action(action_id)
            if action is None:
                raise NotFoundError(f"action not found: {action_id}")
            if run.status != "waiting_approval" or action.status != "proposed":
                raise ConflictError("only a proposed action on a waiting run can be decided")
            action.status = "approved" if decision == "allow" else "denied"
            action.decided_by = actor
            action.updated_at = now
            run.status = "queued"
            run.lease_owner = None
            run.lease_expires_at = None
            tx.emit(
                "action_decided",
                {
                    "action_id": action.id,
                    "tool_call_id": action.tool_call_id,
                    "decision": decision,
                    "actor": actor,
                    "args_hash": action.args_hash,
                },
            )
        return self.get_action(run_id, action_id)

    def reconcile_action(
        self,
        run_id: str,
        action_id: str,
        outcome: str,
        result: Any | None = None,
        actor: str = "operator",
    ) -> ActionRecord:
        if outcome not in {"succeeded", "failed"}:
            raise ConflictError("outcome must be succeeded or failed")
        now = utc_now()
        with self.tx(run_id) as tx:
            run = tx.run
            action = tx.get_action(action_id)
            if action is None:
                raise NotFoundError(f"action not found: {action_id}")
            if action.status != "ambiguous" or action.resolution is not None:
                raise ConflictError("only an unresolved ambiguous action can be reconciled")
            if run.status != "needs_reconcile":
                raise ConflictError("run is not waiting for reconciliation")
            action.resolution = outcome
            action.resolution_json = result
            action.decided_by = actor
            action.updated_at = now
            run.status = "queued"
            run.lease_owner = None
            run.lease_expires_at = None
            tx.emit(
                "action_reconciled",
                {
                    "action_id": action.id,
                    "tool_call_id": action.tool_call_id,
                    "outcome": outcome,
                    "actor": actor,
                },
            )
        return self.get_action(run_id, action_id)

    def cancel_run(self, run_id: str, actor: str = "operator") -> RunRecord:
        now = utc_now()
        with self.tx(run_id) as tx:
            run = tx.run
            if run.status in TERMINAL_STATES:
                return run
            if any(
                action.effect == "write" and action.status == "executing"
                for action in tx.list_actions({"executing"})
            ):
                raise ConflictError(
                    "a write action is currently executing; wait for its result or reconciliation"
                )
            for action in tx.list_actions({"proposed", "approved"}):
                action.status = "invalidated"
                action.updated_at = now
            run.status = "cancelled"
            run.lease_owner = None
            run.lease_expires_at = None
            tx.emit("run_cancelled", {"actor": actor})
        return self.get_run(run_id)

    def fail_run(
        self,
        run_id: str,
        error: str,
        lease: tuple[str, int] | None = None,
    ) -> None:
        with self.tx(run_id, lease=lease) as tx:
            if tx.run.status in TERMINAL_STATES:
                return
            tx.run.status = "failed"
            tx.run.error = error
            tx.run.lease_owner = None
            tx.run.lease_expires_at = None
            tx.emit("run_failed", {"error": error})


__all__ = [
    "ActionRecord",
    "ArtifactRecord",
    "ArtifactStore",
    "ConflictError",
    "EventRecord",
    "EvidenceRecord",
    "LeaseLostError",
    "Ledger",
    "LedgerError",
    "NotFoundError",
    "RunRecord",
    "args_hash",
    "evidence_id_for_call",
    "new_id",
]

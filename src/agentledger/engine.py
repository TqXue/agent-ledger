"""The run loop: model decisions, tool calls, human gates and crash-safe checkpoints."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from .evidence import PointerError, resolve_json_pointer, validate_final_draft
from .ledger import (
    ActionRecord,
    ArtifactRecord,
    EvidenceRecord,
    LeaseLostError,
    Ledger,
    RunRecord,
    args_hash,
    evidence_id_for_call,
    new_id,
)
from .models import ModelProvider
from .prompts import (
    final_format_feedback,
    input_revision_message,
)
from .schemas import (
    EXCLUSIVE_TOOL_NAMES,
    TERMINAL_STATES,
    ArtifactReadArgs,
    FinalDraft,
    ModelResponse,
    RequestInputArgs,
    ToolCall,
    ToolSpec,
)
from .storage import ArtifactStore, canonical_json, utc_now
from .tools import (
    CONTROL_DEFINITIONS,
    ToolBackend,
    ToolConfigurationError,
    ToolGateway,
)

logger = logging.getLogger(__name__)


@dataclass
class PendingTurn:
    assistant_index: int
    content: str | None
    calls: list[ToolCall]
    pending: list[ToolCall]
    turn_revision: int


def inspect_pending_turn(messages: list[dict[str, Any]]) -> PendingTurn | None:
    """Find the last assistant turn and any of its tool calls without results."""

    assistant_index: int | None = None
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "assistant":
            assistant_index = index
            break
    if assistant_index is None:
        return None
    message = messages[assistant_index]
    raw_calls = message.get("tool_calls") or []
    if not raw_calls:
        return None
    result_ids = {
        item.get("tool_call_id")
        for item in messages[assistant_index + 1 :]
        if item.get("role") == "tool"
    }
    calls = [ToolCall.model_validate(item) for item in raw_calls]
    pending = [call for call in calls if call.id not in result_ids]
    return PendingTurn(
        assistant_index=assistant_index,
        content=message.get("content"),
        calls=calls,
        pending=pending,
        turn_revision=int(message.get("_turn_revision", 1)),
    )


def _json_value(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _error_content(error: str, code: str) -> str:
    return _json_value({"ok": False, "error": error, "code": code})


def _success_content(
    result: Any,
    *,
    evidence_id: str,
    artifact_id: str,
    preview_chars: int,
) -> str:
    raw = canonical_json(result)
    truncated = len(raw) > preview_chars
    preview: Any = raw[:preview_chars] + " …[truncated; use artifact_read]" if truncated else result
    return _json_value(
        {
            "ok": True,
            "evidence_id": evidence_id,
            "artifact_id": artifact_id,
            "truncated": truncated,
            "result": preview,
        }
    )


def _validation_errors(exc: ValidationError) -> list[str]:
    errors = []
    for item in exc.errors():
        location = ".".join(str(part) for part in item.get("loc", ())) or "<root>"
        errors.append(f"{location}: {item.get('msg', 'invalid value')}")
    return errors


class RunEngine:
    """Drive one claimed run until it pauses, finishes or loses its lease."""

    def __init__(
        self,
        *,
        ledger: Ledger,
        artifacts: ArtifactStore,
        backend: ToolBackend,
        specs: list[ToolSpec],
        provider: ModelProvider,
        run: RunRecord,
        worker_id: str,
        lease_epoch: int,
        preview_chars: int = 1800,
    ) -> None:
        self.ledger = ledger
        self.artifacts = artifacts
        self.backend = backend
        self.provider = provider
        self.run_id = run.id
        self.worker_id = worker_id
        self.lease = (worker_id, lease_epoch)
        self.preview_chars = preview_chars
        self.gateway = ToolGateway(run.profile, backend, specs)
        self.view = self.gateway.view()
        self.contract_hash = self.gateway.contract_hash()

    # -- basic helpers ---------------------------------------------------------
    def _fail(self, error: str) -> None:
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            if tx.run.status in TERMINAL_STATES:
                return
            tx.run.status = "failed"
            tx.run.error = error
            tx.run.lease_owner = None
            tx.run.lease_expires_at = None
            tx.emit("run_failed", {"error": error})

    def _find_action(self, run_id: str, tool_call_id: str) -> ActionRecord | None:
        for action in self.ledger.list_actions(run_id):
            if action.tool_call_id == tool_call_id:
                return action
        return None

    def _in_flight_action(self, run: RunRecord, turn: PendingTurn) -> ActionRecord | None:
        by_call = {action.tool_call_id: action for action in self.ledger.list_actions(run.id)}
        for call in turn.pending:
            action = by_call.get(call.id)
            if action is not None and action.status in {"executing", "ambiguous"}:
                return action
        return None

    def _is_exclusive(self, name: str) -> bool:
        if name in EXCLUSIVE_TOOL_NAMES:
            return True
        try:
            return self.gateway.resolve(name).effect == "write" and name not in CONTROL_DEFINITIONS
        except ToolConfigurationError:
            return False

    def _lease_is_current(self, run: RunRecord) -> bool:
        return (
            run.status == "running"
            and run.lease_owner == self.worker_id
            and run.lease_epoch == self.lease[1]
            and run.lease_expires_at is not None
            and run.lease_expires_at > time.time()
        )

    # -- main loop -------------------------------------------------------------
    def drive(self) -> None:
        while True:
            run = self.ledger.get_run(self.run_id)
            if not self._lease_is_current(run):
                return
            turn = inspect_pending_turn(run.messages)
            if turn is not None and turn.pending:
                if len(turn.calls) > 1 and any(
                    self._is_exclusive(call.name) for call in turn.calls
                ):
                    self._reject_exclusive_batch(turn)
                    continue
                in_flight = self._in_flight_action(run, turn)
                if in_flight is not None:
                    self._process_call(run, turn, turn.pending[0])
                    continue
                if turn.turn_revision < run.input_revision:
                    self._close_stale_turn(turn)
                    continue
                self._process_call(run, turn, turn.pending[0])
                continue

            if run.last_announced_revision < run.input_revision:
                self._announce_input()
                continue

            if run.model_calls >= run.profile.max_model_calls:
                self._fail("model call budget exhausted")
                return
            try:
                response = self.provider.complete(run.messages, self.view.tools_for_model)
            except Exception as exc:
                with suppress(LeaseLostError):
                    self.ledger.fail_run(
                        self.run_id,
                        f"model provider error: {exc}",
                        lease=self.lease,
                    )
                return
            self._record_model_response(run, response)

    def _record_model_response(self, run: RunRecord, response: ModelResponse) -> None:
        tool_calls = [
            {"id": call.id, "name": call.name, "arguments": call.arguments}
            for call in response.tool_calls
        ]
        now = utc_now()
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            tx.run.model_calls += 1
            tx.run.tool_calls += len(tool_calls)
            tx.append_assistant(
                response.content,
                tool_calls,
                turn_revision=run.input_revision,
                usage=response.usage,
                finish_reason=response.finish_reason,
            )
            ids = [call["id"] for call in tool_calls]
            if len(ids) != len(set(ids)):
                tx.run.status = "failed"
                tx.run.error = "model returned duplicate tool_call_id values"
                tx.run.lease_owner = None
                tx.run.lease_expires_at = None
                tx.emit("run_failed", {"error": tx.run.error})
                return
            if not tool_calls:
                tx.run.invalid_final_attempts += 1
                if tx.run.invalid_final_attempts >= tx.run.profile.max_finalization_failures:
                    tx.run.status = "failed"
                    tx.run.error = "model did not call submit_final"
                    tx.run.lease_owner = None
                    tx.run.lease_expires_at = None
                    tx.emit("run_failed", {"error": tx.run.error})
                else:
                    tx.append_user_message(final_format_feedback())
                return
            if tx.run.tool_calls > tx.run.profile.max_tool_calls:
                tx.run.status = "failed"
                tx.run.error = "tool call budget exhausted"
                tx.run.lease_owner = None
                tx.run.lease_expires_at = None
                tx.emit("run_failed", {"error": tx.run.error})
                return
            tx.run.error = None
            tx.run.updated_at = now

    def _announce_input(self) -> None:
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            revision = tx.run.input_revision
            tx.run.last_announced_revision = revision
            tx.append_user_message(input_revision_message(tx.run.input, revision))

    def _reject_exclusive_batch(self, turn: PendingTurn) -> None:
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            current = inspect_pending_turn(tx.run.messages)
            if current is None or not current.pending:
                return
            for call in current.pending:
                tx.append_tool_result(
                    call.id,
                    call.name,
                    _error_content(
                        "submit_final, request_input and write tools must each be the only tool "
                        "call in an assistant turn. Reissue the calls separately.",
                        "exclusive_call_must_be_alone",
                    ),
                )

    def _close_stale_turn(self, turn: PendingTurn) -> None:
        now = utc_now()
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            current = inspect_pending_turn(tx.run.messages)
            if current is None or not current.pending:
                return
            for call in current.pending:
                action = tx.get_action_by_call(call.id)
                if action is not None and action.status in {"executing", "ambiguous"}:
                    raise RuntimeError("in-flight action should have been resolved before discard")
                if call.name == "request_input":
                    tx.append_tool_result(
                        call.id,
                        call.name,
                        _json_value(
                            {
                                "ok": True,
                                "input": tx.run.input,
                                "input_revision": tx.run.input_revision,
                                "note": "Input supplied by the operator.",
                            }
                        ),
                    )
                    tx.run.pending_input_request = None
                    continue
                if action is not None and action.status in {"proposed", "approved"}:
                    action.status = "invalidated"
                    action.updated_at = now
                    tx.emit(
                        "action_invalidated",
                        {"action_id": action.id, "reason": "input_revision_changed"},
                    )
                tx.append_tool_result(
                    call.id,
                    call.name,
                    _error_content(
                        "Not executed: the run input changed after this decision was generated. "
                        "Reassess the new input before acting.",
                        "input_revision_changed",
                    ),
                )
            if tx.run.last_announced_revision < tx.run.input_revision:
                tx.run.last_announced_revision = tx.run.input_revision
                tx.append_user_message(input_revision_message(tx.run.input, tx.run.input_revision))

    # -- tool dispatch ---------------------------------------------------------
    def _process_call(self, run: RunRecord, turn: PendingTurn, call: ToolCall) -> None:
        if call.name in CONTROL_DEFINITIONS:
            if call.name == "submit_final":
                self._handle_submit_final(turn, call)
            elif call.name == "request_input":
                self._handle_request_input(turn, call)
            elif call.name == "artifact_read":
                self._handle_artifact_read(call)
            return
        if call.name not in self.view.allowed:
            self._record_error(
                call,
                f"tool {call.name!r} is not allowed by this run's policy",
                "tool_not_allowed",
            )
            return
        spec = self.gateway.resolve(call.name)
        action = self._find_action(run.id, call.id)
        if action is not None and (
            action.tool_name != call.name or action.args_hash != args_hash(call.arguments)
        ):
            self._record_error(
                call,
                "this tool_call_id was already used with different tool arguments",
                "duplicate_tool_call_id",
            )
            return
        if (
            action is not None
            and action.effect == "write"
            and action.status in {"proposed", "approved"}
            and action.contract_hash != self.contract_hash
        ):
            with self.ledger.tx(self.run_id, lease=self.lease) as tx:
                stored = tx.get_action(action.id)
                if stored is not None and stored.status in {"proposed", "approved"}:
                    stored.status = "invalidated"
                    stored.updated_at = utc_now()
                    tx.emit(
                        "action_invalidated",
                        {"action_id": stored.id, "reason": "tool_contract_changed"},
                    )
                tx.append_tool_result(
                    call.id,
                    call.name,
                    _error_content(
                        "The tool contract changed before this action could execute; "
                        "the approval is no longer valid.",
                        "tool_contract_changed",
                    ),
                )
            return
        errors = self.gateway.validate_model_arguments(call.name, call.arguments)
        if errors:
            self._record_error(
                call,
                "invalid tool arguments: " + "; ".join(errors),
                "invalid_arguments",
            )
            return
        if spec.effect == "write":
            self._handle_write(turn, call, action)
        else:
            self._handle_read(turn, call, action)

    def _record_error(self, call: ToolCall, error: str, code: str) -> None:
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            tx.append_tool_result(call.id, call.name, _error_content(error, code))

    def _new_action(
        self,
        call: ToolCall,
        *,
        effect: str,
        status: str,
        revision: int,
        attempts: int,
        rationale: str | None,
        idempotency_key: str | None,
    ) -> ActionRecord:
        now = utc_now()
        return ActionRecord(
            id=new_id("act"),
            run_id=self.run_id,
            tool_call_id=call.id,
            tool_name=call.name,
            effect=effect,
            args=call.arguments,
            args_hash=args_hash(call.arguments),
            contract_hash=self.contract_hash,
            status=status,
            idempotency_key=idempotency_key,
            rationale=rationale,
            revision=revision,
            attempts=attempts,
            error=None,
            evidence_id=None,
            artifact_id=None,
            resolution=None,
            resolution_json=None,
            decided_by=None,
            created_at=now,
            updated_at=now,
        )

    def _commit_success(
        self,
        action_id: str,
        result: Any,
        call: ToolCall,
        *,
        manual: bool = False,
    ) -> None:
        digest, size, _text = self.artifacts.put_json(result)
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            action = tx.get_action(action_id)
            if action is None:
                raise RuntimeError(f"action disappeared: {action_id}")
            existing_ids = {item.id for item in tx.list_evidence()}
            evidence_id = evidence_id_for_call(call.id, existing_ids)
            artifact_id = new_id("art")
            now = utc_now()
            evidence = EvidenceRecord(
                run_id=self.run_id,
                id=evidence_id,
                artifact_id=artifact_id,
                artifact_sha256=digest,
                pointer=None,
                revision=action.revision,
                tool_call_id=call.id,
                created_at=now,
            )
            artifact = ArtifactRecord(
                id=artifact_id,
                run_id=self.run_id,
                sha256=digest,
                size=size,
                content_type="application/json",
                source=action.tool_name,
                revision=action.revision,
                created_at=now,
            )
            tx.add_artifact(artifact)
            tx.add_evidence(evidence)
            action.status = "succeeded"
            action.error = None
            action.evidence_id = evidence_id
            action.artifact_id = artifact_id
            action.updated_at = now
            tx.append_tool_result(
                call.id,
                call.name,
                _success_content(
                    result,
                    evidence_id=evidence_id,
                    artifact_id=artifact_id,
                    preview_chars=self.preview_chars,
                ),
                action_id=action.id,
                evidence_id=evidence_id,
                artifact_id=artifact_id,
            )
            tx.emit(
                "action_completed",
                {
                    "action_id": action.id,
                    "tool_call_id": call.id,
                    "status": "succeeded",
                    "evidence_id": evidence_id,
                    "artifact_id": artifact_id,
                    "manual": manual,
                },
            )

    def _commit_failure(
        self,
        action_id: str,
        call: ToolCall,
        error: str,
        code: str,
    ) -> None:
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            action = tx.get_action(action_id)
            if action is None:
                raise RuntimeError(f"action disappeared: {action_id}")
            action.status = "failed"
            action.error = error
            action.updated_at = utc_now()
            tx.append_tool_result(
                call.id,
                call.name,
                _error_content(error, code),
                action_id=action.id,
            )
            tx.emit(
                "action_completed",
                {"action_id": action.id, "tool_call_id": call.id, "status": "failed"},
            )

    def _mark_ambiguous(self, action_id: str, error: str) -> None:
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            action = tx.get_action(action_id)
            if action is None:
                raise RuntimeError(f"action disappeared: {action_id}")
            if action.status in {"succeeded", "failed"}:
                return
            action.status = "ambiguous"
            action.error = error
            action.updated_at = utc_now()
            tx.run.status = "needs_reconcile"
            tx.run.lease_owner = None
            tx.run.lease_expires_at = None
            tx.emit(
                "action_ambiguous",
                {
                    "action_id": action.id,
                    "tool_call_id": action.tool_call_id,
                    "tool_name": action.tool_name,
                    "reason": error,
                },
            )

    # -- read tools ------------------------------------------------------------
    def _handle_read(
        self,
        turn: PendingTurn,
        call: ToolCall,
        action: ActionRecord | None,
    ) -> None:
        if action is None:
            with self.ledger.tx(self.run_id, lease=self.lease) as tx:
                if tx.run.input_revision != turn.turn_revision:
                    return
                existing = tx.get_action_by_call(call.id)
                if existing is not None:
                    return
                action = self._new_action(
                    call,
                    effect="read",
                    status="executing",
                    revision=turn.turn_revision,
                    attempts=1,
                    rationale=turn.content,
                    idempotency_key=None,
                )
                tx.add_action(action)
                tx.emit(
                    "action_started",
                    {
                        "action_id": action.id,
                        "tool_call_id": call.id,
                        "tool_name": call.name,
                        "effect": "read",
                        "attempts": action.attempts,
                    },
                )
            action = self.ledger.get_action(self.run_id, action.id)
        elif action.status == "executing":
            with self.ledger.tx(self.run_id, lease=self.lease) as tx:
                stored = tx.get_action(action.id)
                if stored is None:
                    raise RuntimeError("read action disappeared")
                stored.attempts += 1
                stored.error = None
                stored.updated_at = utc_now()
                tx.emit(
                    "action_retry",
                    {
                        "action_id": stored.id,
                        "tool_call_id": call.id,
                        "attempts": stored.attempts,
                    },
                )
            action = self.ledger.get_action(self.run_id, action.id)
        else:
            self._record_error(
                call,
                f"read action is in unexpected state {action.status}",
                "inconsistent_action_state",
            )
            return

        try:
            outcome = self.backend.call_tool(
                call.name,
                self.gateway.execution_arguments(call.name, call.arguments, None),
            )
        except Exception as exc:
            self._commit_failure(action.id, call, f"read tool failed: {exc}", "tool_exception")
            return
        if outcome.ok:
            self._commit_success(action.id, outcome.result, call)
        else:
            self._commit_failure(
                action.id,
                call,
                outcome.error or "read tool returned an error",
                outcome.code or "tool_error",
            )

    # -- write tools -----------------------------------------------------------
    def _handle_write(
        self,
        turn: PendingTurn,
        call: ToolCall,
        action: ActionRecord | None,
    ) -> None:
        if action is None:
            self._propose_write(turn, call)
            return
        if action.status == "proposed":
            with self.ledger.tx(self.run_id, lease=self.lease) as tx:
                stored = tx.get_action(action.id)
                if stored is None:
                    raise RuntimeError("write action disappeared")
                if tx.run.input_revision != turn.turn_revision:
                    stored.status = "invalidated"
                    stored.updated_at = utc_now()
                    return
                tx.run.status = "waiting_approval"
                tx.run.lease_owner = None
                tx.run.lease_expires_at = None
            return
        if action.status == "approved":
            self._execute_approved_write(turn, call, action)
            return
        if action.status in {"executing", "ambiguous"}:
            self._resolve_write(turn, call, action)
            return
        if action.status == "denied":
            self._record_error(call, "the operator denied this write action", "approval_denied")
            return
        if action.status == "invalidated":
            self._record_error(
                call,
                "the approval for this action was invalidated; propose it again if still needed",
                "approval_invalidated",
            )
            return
        self._record_error(
            call,
            f"write action is in unexpected state {action.status}",
            "inconsistent_action_state",
        )

    def _propose_write(self, turn: PendingTurn, call: ToolCall) -> None:
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            if tx.run.input_revision != turn.turn_revision:
                return
            if tx.get_action_by_call(call.id) is not None:
                return
            action = self._new_action(
                call,
                effect="write",
                status="proposed",
                revision=tx.run.input_revision,
                attempts=0,
                rationale=turn.content,
                idempotency_key=f"{tx.run.id}:{call.id}",
            )
            tx.add_action(action)
            tx.emit(
                "action_proposed",
                {
                    "action_id": action.id,
                    "tool_call_id": call.id,
                    "tool_name": call.name,
                    "args": action.args,
                    "args_hash": action.args_hash,
                    "contract_hash": action.contract_hash,
                    "input_revision": action.revision,
                    "profile_id": tx.run.profile.id,
                    "profile_version": tx.run.profile.version,
                    "rationale": action.rationale,
                },
            )
            tx.run.status = "waiting_approval"
            tx.run.lease_owner = None
            tx.run.lease_expires_at = None

    def _execute_approved_write(
        self,
        turn: PendingTurn,
        call: ToolCall,
        action: ActionRecord,
    ) -> None:
        should_execute = False
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            stored = tx.get_action(action.id)
            if stored is None:
                raise RuntimeError("write action disappeared")
            if stored.status != "approved":
                return
            if (
                tx.run.input_revision != turn.turn_revision
                or stored.revision != tx.run.input_revision
            ):
                stored.status = "invalidated"
                stored.updated_at = utc_now()
                tx.emit(
                    "action_invalidated",
                    {"action_id": stored.id, "reason": "input_revision_changed"},
                )
                if tx.run.input_revision == turn.turn_revision:
                    tx.append_tool_result(
                        call.id,
                        call.name,
                        _error_content(
                            "This approval belongs to a different input revision.",
                            "approval_invalidated",
                        ),
                    )
                return
            if stored.contract_hash != self.contract_hash:
                stored.status = "invalidated"
                stored.updated_at = utc_now()
                tx.emit(
                    "action_invalidated",
                    {"action_id": stored.id, "reason": "tool_contract_changed"},
                )
                tx.append_tool_result(
                    call.id,
                    call.name,
                    _error_content(
                        "The tool contract changed after approval; the approval is no longer valid.",
                        "tool_contract_changed",
                    ),
                )
                return
            stored.status = "executing"
            stored.attempts += 1
            stored.error = None
            stored.updated_at = utc_now()
            tx.emit(
                "action_started",
                {
                    "action_id": stored.id,
                    "tool_call_id": call.id,
                    "tool_name": call.name,
                    "effect": "write",
                    "attempts": stored.attempts,
                },
            )
            should_execute = True
        if not should_execute:
            return
        self._dispatch_write(action, call)

    def _dispatch_write(self, action: ActionRecord, call: ToolCall) -> None:
        try:
            outcome = self.backend.call_tool(
                call.name,
                self.gateway.execution_arguments(call.name, action.args, action.idempotency_key),
            )
        except Exception as exc:
            logger.warning("write tool %s failed; attempting reconciliation: %s", call.name, exc)
            self._recover_write(action.id, call)
            return
        if outcome.ok:
            self._commit_success(action.id, outcome.result, call)
        else:
            self._commit_failure(
                action.id,
                call,
                outcome.error or "write tool returned an error",
                outcome.code or "tool_error",
            )

    def _resolve_write(
        self,
        turn: PendingTurn,
        call: ToolCall,
        action: ActionRecord,
    ) -> None:
        if action.status == "ambiguous" and action.resolution is not None:
            if action.resolution == "succeeded":
                result = (
                    action.resolution_json
                    if action.resolution_json is not None
                    else {
                        "reconciled": True,
                        "action_id": action.id,
                        "tool_call_id": call.id,
                        "note": "Operator confirmed the side effect succeeded.",
                    }
                )
                self._commit_success(action.id, result, call, manual=True)
            else:
                self._commit_failure(
                    action.id,
                    call,
                    "Operator reconciliation marked the action failed.",
                    "reconciled_failed",
                )
            return
        self._recover_write(action.id, call)

    def _recover_write(self, action_id: str, call: ToolCall) -> None:
        action = self.ledger.get_action(self.run_id, action_id)
        if action.status == "ambiguous":
            if action.resolution is not None:
                self._resolve_write(
                    PendingTurn(-1, None, [call], [call], action.revision), call, action
                )
                return
            self._mark_ambiguous(action.id, action.error or "unresolved side effect")
            return
        if action.contract_hash != self.contract_hash:
            self._mark_ambiguous(
                action.id,
                "The tool contract changed while the action result was unknown; "
                "operator reconciliation is required.",
            )
            return
        spec = self.gateway.resolve(call.name)
        fallback_retry = False
        if spec.reconcile_tool:
            try:
                outcome = self.backend.call_tool(
                    spec.reconcile_tool,
                    {"idempotency_key": action.idempotency_key},
                )
                if outcome.ok and isinstance(outcome.result, dict):
                    state = outcome.result.get("state")
                    if state == "succeeded":
                        self._commit_success(
                            action.id, outcome.result.get("result"), call, manual=False
                        )
                        return
                    if state == "failed":
                        self._commit_failure(
                            action.id,
                            call,
                            "reconciliation recorded that the operation failed",
                            "reconciled_failed",
                        )
                        return
                    fallback_retry = True if state == "not_found" else spec.idempotent
                else:
                    fallback_retry = spec.idempotent
            except Exception:
                fallback_retry = spec.idempotent
        else:
            fallback_retry = spec.idempotent

        if not fallback_retry:
            self._mark_ambiguous(
                action.id,
                "The side effect may have occurred and the tool provides no safe retry or "
                "reconciliation path.",
            )
            return

        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            stored = tx.get_action(action.id)
            if stored is None:
                raise RuntimeError("write action disappeared")
            stored.attempts += 1
            stored.updated_at = utc_now()
            tx.emit(
                "action_retry",
                {
                    "action_id": stored.id,
                    "tool_call_id": call.id,
                    "attempts": stored.attempts,
                    "reason": "idempotent retry after unknown result",
                },
            )
        try:
            outcome = self.backend.call_tool(
                call.name,
                self.gateway.execution_arguments(call.name, action.args, action.idempotency_key),
            )
        except Exception as exc:
            self._mark_ambiguous(action.id, f"retry result is still unknown: {exc}")
            return
        if outcome.ok:
            self._commit_success(action.id, outcome.result, call)
        else:
            self._commit_failure(
                action.id,
                call,
                outcome.error or "write tool returned an error on retry",
                outcome.code or "tool_error",
            )

    # -- control tools ---------------------------------------------------------
    def _handle_request_input(self, turn: PendingTurn, call: ToolCall) -> None:
        try:
            args = RequestInputArgs.model_validate(call.arguments)
        except ValidationError as exc:
            self._record_error(
                call,
                "invalid request_input arguments: " + "; ".join(_validation_errors(exc)),
                "invalid_arguments",
            )
            return
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            if tx.run.input_revision != turn.turn_revision:
                return
            tx.run.pending_input_request = {
                "tool_call_id": call.id,
                "question": args.question,
                "fields": [field.model_dump() for field in args.fields],
                "input_revision": tx.run.input_revision,
            }
            tx.run.status = "waiting_input"
            tx.run.lease_owner = None
            tx.run.lease_expires_at = None
            tx.emit("input_requested", tx.run.pending_input_request)

    def _handle_artifact_read(self, call: ToolCall) -> None:
        try:
            args = ArtifactReadArgs.model_validate(call.arguments)
        except ValidationError as exc:
            self._record_error(
                call,
                "invalid artifact_read arguments: " + "; ".join(_validation_errors(exc)),
                "invalid_arguments",
            )
            return
        artifact = self.ledger.get_artifact(self.run_id, args.artifact_id)
        try:
            raw = self.artifacts.get_bytes(artifact.sha256)
            if hashlib.sha256(raw).hexdigest() != artifact.sha256:
                raise ValueError("artifact integrity check failed")
            document = json.loads(raw.decode("utf-8"))
            value = (
                resolve_json_pointer(document, args.pointer)
                if args.pointer is not None
                else document
            )
            rendered = (
                value
                if isinstance(value, str) and len(value) <= args.max_chars
                else canonical_json(value)[: args.max_chars]
            )
            truncated = len(canonical_json(value)) > args.max_chars
            content = _json_value(
                {
                    "ok": True,
                    "artifact_id": artifact.id,
                    "pointer": args.pointer,
                    "truncated": truncated,
                    "content": rendered,
                }
            )
        except (OSError, ValueError, PointerError, json.JSONDecodeError) as exc:
            self._record_error(call, f"cannot read artifact: {exc}", "artifact_error")
            return
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            tx.append_tool_result(call.id, call.name, content)

    def _handle_submit_final(self, turn: PendingTurn, call: ToolCall) -> None:
        with self.ledger.tx(self.run_id, lease=self.lease) as tx:
            if tx.run.input_revision != turn.turn_revision:
                return
            if tx.run.pending_input_request is not None:
                self._record_final_failure(
                    tx,
                    call,
                    ["cannot finalize while an input request is still open"],
                )
                return
            try:
                draft = FinalDraft.model_validate(call.arguments)
            except ValidationError as exc:
                self._record_final_failure(tx, call, _validation_errors(exc))
                return
            report, errors = validate_final_draft(
                draft,
                required_facts=tx.run.profile.required_facts,
                required_judgments=tx.run.profile.required_judgments,
                current_revision=tx.run.input_revision,
                evidence_lookup=tx.get_evidence,
                artifact_lookup=tx.get_artifact,
                action_lookup=tx.get_action_by_call,
                store=self.artifacts,
            )
            if errors or report is None:
                self._record_final_failure(tx, call, errors or ["finalization failed"])
                return
            tx.append_tool_result(
                call.id,
                call.name,
                _json_value(
                    {
                        "ok": True,
                        "accepted": True,
                        "input_revision": tx.run.input_revision,
                    }
                ),
            )
            tx.run.final_report = report
            tx.run.status = "completed"
            tx.run.error = None
            tx.run.lease_owner = None
            tx.run.lease_expires_at = None
            tx.emit("run_completed", {"final_report": report})

    def _record_final_failure(self, tx: Any, call: ToolCall, errors: list[str]) -> None:
        tx.append_tool_result(
            call.id,
            call.name,
            _json_value({"ok": False, "code": "finalization_failed", "errors": errors}),
        )
        tx.run.invalid_final_attempts += 1
        tx.emit(
            "finalization_failed",
            {"tool_call_id": call.id, "errors": errors, "attempt": tx.run.invalid_final_attempts},
        )
        if tx.run.invalid_final_attempts >= tx.run.profile.max_finalization_failures:
            tx.run.status = "failed"
            tx.run.error = "final report failed validation too many times"
            tx.run.lease_owner = None
            tx.run.lease_expires_at = None
            tx.emit("run_failed", {"error": tx.run.error})


class Worker:
    """Claim runs, heartbeat their leases and drive them with injected adapters."""

    def __init__(
        self,
        *,
        ledger: Ledger,
        artifacts: ArtifactStore,
        backend: ToolBackend,
        specs: list[ToolSpec],
        provider_factory: Callable[[RunRecord], ModelProvider],
        worker_id: str | None = None,
        lease_seconds: float = 30.0,
        heartbeat: bool = True,
        preview_chars: int = 1800,
    ) -> None:
        self.ledger = ledger
        self.artifacts = artifacts
        self.backend = backend
        self.specs = specs
        self.provider_factory = provider_factory
        self.worker_id = worker_id or f"worker-{new_id('w')[-8:]}"
        self.lease_seconds = lease_seconds
        self.heartbeat_enabled = heartbeat
        self.preview_chars = preview_chars

    def _heartbeat_loop(self, run: RunRecord, stop: threading.Event) -> None:
        interval = max(0.2, min(self.lease_seconds / 3.0, 5.0))
        while not stop.wait(interval):
            try:
                if not self.ledger.heartbeat(
                    run.id, self.worker_id, run.lease_epoch, self.lease_seconds
                ):
                    return
            except Exception:
                logger.exception("heartbeat failed for run %s", run.id)

    def run_once(self) -> bool:
        claimed = self.ledger.claim_next(self.worker_id, self.lease_seconds)
        if claimed is None:
            return False
        stop = threading.Event()
        heartbeat_thread: threading.Thread | None = None
        if self.heartbeat_enabled:
            heartbeat_thread = threading.Thread(
                target=self._heartbeat_loop,
                args=(claimed, stop),
                name=f"heartbeat-{claimed.id}",
                daemon=True,
            )
            heartbeat_thread.start()
        try:
            provider = self.provider_factory(claimed)
            engine = RunEngine(
                ledger=self.ledger,
                artifacts=self.artifacts,
                backend=self.backend,
                specs=self.specs,
                provider=provider,
                run=claimed,
                worker_id=self.worker_id,
                lease_epoch=claimed.lease_epoch,
                preview_chars=self.preview_chars,
            )
            engine.drive()
        except LeaseLostError:
            logger.info("worker %s lost the lease for %s", self.worker_id, claimed.id)
        except Exception as exc:
            logger.exception("worker %s failed while driving %s", self.worker_id, claimed.id)
            with suppress(LeaseLostError):
                self.ledger.fail_run(
                    claimed.id,
                    f"worker error: {exc}",
                    lease=(self.worker_id, claimed.lease_epoch),
                )
        finally:
            stop.set()
            if heartbeat_thread is not None:
                heartbeat_thread.join(timeout=1.0)
        return True

    def run_forever(self, poll_seconds: float = 0.5) -> None:
        while True:
            processed = self.run_once()
            if not processed:
                time.sleep(poll_seconds)

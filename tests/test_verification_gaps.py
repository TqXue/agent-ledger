from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentledger.api import create_app
from agentledger.demo_store import DEMO_CATALOG
from agentledger.engine import Worker
from agentledger.schemas import AgentProfile, ToolSpec
from agentledger.settings import Settings
from agentledger.tools import ToolDefinition, ToolOutcome

from .conftest import Harness, scripted_factory


def make_profile(
    tools: list[str],
    *,
    required_facts: list[str] | None = None,
    required_judgments: list[str] | None = None,
    max_model_calls: int = 10,
    max_tool_calls: int = 20,
    max_finalization_failures: int = 3,
) -> AgentProfile:
    return AgentProfile(
        id="verification-gap-test",
        version="test-1",
        allowed_tools=tools,
        required_facts=required_facts or [],
        required_judgments=required_judgments or [],
        max_model_calls=max_model_calls,
        max_tool_calls=max_tool_calls,
        max_finalization_failures=max_finalization_failures,
    )


def make_worker(
    harness: Harness,
    turns: list[dict[str, Any]],
    *,
    backend: Any,
    specs: list[ToolSpec],
) -> Worker:
    return Worker(
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        backend=backend,
        specs=specs,
        provider_factory=scripted_factory(turns),
        worker_id="verification-gap-worker",
        heartbeat=False,
        lease_seconds=60,
    )


class UncertainWriteBackend:
    """Apply a write, lose the response, and provide no automatic reconciliation."""

    def __init__(self) -> None:
        self.calls = 0
        self.effects = 0

    def list_tools(self) -> list[ToolDefinition]:
        return [
            ToolDefinition(
                name="test_apply",
                description="A non-idempotent write used to force manual reconciliation.",
                input_schema={
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                    "additionalProperties": False,
                },
            )
        ]

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name != "test_apply":
            return ToolOutcome(ok=False, error="unknown tool", code="not_found")
        self.calls += 1
        self.effects += 1
        raise ConnectionError("response lost after effect")


def apply_spec() -> ToolSpec:
    return ToolSpec(
        name="test_apply",
        description="test write",
        effect="write",
        idempotent=False,
    )


def final_turn(
    call_id: str,
    *,
    claim_action: bool,
) -> dict[str, Any]:
    actions = (
        [{"tool_call_id": "call_apply", "description": "Applied once."}] if claim_action else []
    )
    return {
        "content": "Submit the report.",
        "tool_calls": [
            {
                "id": call_id,
                "name": "submit_final",
                "arguments": {
                    "summary": "The run finished.",
                    "facts": [],
                    "judgments": [],
                    "actions": actions,
                },
            }
        ],
    }


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_manual_reconciliation_api_is_required_and_never_replays_the_write(
    harness: Harness, outcome: str
) -> None:
    backend = UncertainWriteBackend()
    profile = make_profile(["test_apply"])
    turns: list[dict[str, Any]] = [
        {
            "content": "Request the write.",
            "tool_calls": [
                {
                    "id": "call_apply",
                    "name": "test_apply",
                    "arguments": {"target": "demo"},
                }
            ],
        }
    ]
    if outcome == "succeeded":
        turns.append(final_turn("call_final", claim_action=True))
    else:
        # The first attempt incorrectly claims success; the gate must reject it.
        turns.append(final_turn("call_final_bad", claim_action=True))
        turns.append(final_turn("call_final_good", claim_action=False))

    run = harness.ledger.create_run(profile, {"target": "demo"})
    worker = make_worker(harness, turns, backend=backend, specs=[apply_spec()])
    app = create_app(
        Settings(
            db_path=harness.db.path,
            artifact_dir=harness.artifacts.root,
            profile_path=harness.profile_file,
            demo_store_path=harness.store.path,
        ),
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        profile=profile,
    )
    with TestClient(app) as client:
        assert worker.run_once()
        waiting = client.get(f"/v1/runs/{run.id}").json()
        assert waiting["status"] == "waiting_approval"
        action_id = waiting["pending_actions"][0]["id"]

        too_early = client.post(
            f"/v1/runs/{run.id}/actions/{action_id}/reconcile",
            json={"outcome": "succeeded"},
        )
        assert too_early.status_code == 409

        decided = client.post(
            f"/v1/runs/{run.id}/actions/{action_id}/decision",
            json={"decision": "allow", "actor": "test"},
        )
        assert decided.status_code == 200
        assert worker.run_once()

        waiting_for_operator = client.get(f"/v1/runs/{run.id}").json()
        assert waiting_for_operator["status"] == "needs_reconcile"
        ambiguous = waiting_for_operator["pending_actions"][0]
        assert ambiguous["status"] == "ambiguous"
        assert backend.calls == 1 and backend.effects == 1
        assert worker.run_once() is False

        body: dict[str, Any] = {"outcome": outcome, "actor": "test"}
        if outcome == "succeeded":
            body["result"] = {"applied": True}
        reconciled = client.post(
            f"/v1/runs/{run.id}/actions/{action_id}/reconcile",
            json=body,
        )
        assert reconciled.status_code == 200, reconciled.text
        repeated = client.post(
            f"/v1/runs/{run.id}/actions/{action_id}/reconcile",
            json=body,
        )
        assert repeated.status_code == 409

        assert worker.run_once()
        final = client.get(f"/v1/runs/{run.id}").json()
        assert final["status"] == "completed", final["error"]
        action = harness.ledger.get_action(run.id, action_id)
        assert action.status == outcome
        assert backend.calls == 1 and backend.effects == 1
        if outcome == "succeeded":
            assert final["final_report"]["actions"][0]["tool_call_id"] == "call_apply"
            assert not [
                event
                for event in harness.ledger.list_events(run.id)
                if event.type == "finalization_failed"
            ]
        else:
            assert final["final_report"]["actions"] == []
            failures = [
                event
                for event in harness.ledger.list_events(run.id)
                if event.type == "finalization_failed"
            ]
            assert len(failures) == 1
            assert any(
                "not a successful write action" in error for error in failures[0].payload["errors"]
            )


class ChangingSchemaBackend:
    """Expose a changed write-tool schema after the first worker pauses."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.changed = False

    def list_tools(self) -> list[ToolDefinition]:
        tools = self.inner.list_tools()
        if not self.changed:
            return tools
        changed = []
        for tool in tools:
            if tool.name == "change_retry_job":
                schema = deepcopy(tool.input_schema)
                schema.setdefault("properties", {})["operator_note"] = {"type": "string"}
                tool = ToolDefinition(tool.name, tool.description, schema)
            changed.append(tool)
        return changed

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        return self.inner.call_tool(name, arguments)


def test_approved_write_is_invalidated_when_its_tool_contract_changes(harness: Harness) -> None:
    backend = ChangingSchemaBackend(harness.backend)
    until_invalidation = [
        {
            "content": "Propose the write.",
            "tool_calls": [
                {
                    "id": "call_retry",
                    "name": "change_retry_job",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        },
        final_turn("call_final", claim_action=False),
    ]
    profile = make_profile(["change_retry_job"])
    run = harness.ledger.create_run(profile, {"job_id": "job-1001"})
    worker = make_worker(harness, until_invalidation, backend=backend, specs=DEMO_CATALOG)
    assert worker.run_once()
    proposal = next(
        action for action in harness.ledger.list_actions(run.id) if action.status == "proposed"
    )
    harness.ledger.decide_action(run.id, proposal.id, "allow", actor="test")

    backend.changed = True
    assert worker.run_once()
    final = harness.ledger.get_run(run.id)
    assert final.status == "completed", final.error
    action = harness.ledger.get_action(run.id, proposal.id)
    assert action.status == "invalidated"
    assert harness.store.job_status("job-1001")["retries"] == 0
    invalidations = [
        event
        for event in harness.ledger.list_events(run.id)
        if event.type == "action_invalidated"
        and event.payload.get("reason") == "tool_contract_changed"
    ]
    assert len(invalidations) == 1
    assert final.final_report is not None
    assert final.final_report["actions"] == []


def test_model_call_budget_stops_before_another_model_turn(harness: Harness) -> None:
    profile = make_profile(["ops_job_status"], max_model_calls=1)
    turns = [
        {
            "content": "Read once.",
            "tool_calls": [
                {
                    "id": "call_status",
                    "name": "ops_job_status",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        }
    ]
    run = harness.ledger.create_run(profile, {"job_id": "job-1001"})
    worker = make_worker(harness, turns, backend=harness.backend, specs=DEMO_CATALOG)
    assert worker.run_once()
    final = harness.ledger.get_run(run.id)
    assert final.status == "failed"
    assert final.error == "model call budget exhausted"
    assert final.model_calls == 1
    events = harness.ledger.list_events(run.id)
    assert sum(1 for event in events if event.type == "model_responded") == 1
    assert any(event.type == "run_failed" for event in events)


def test_tool_call_budget_blocks_the_whole_over_budget_response(harness: Harness) -> None:
    profile = make_profile(["ops_job_status"], max_tool_calls=1)
    turns = [
        {
            "content": "Try two calls at once.",
            "tool_calls": [
                {
                    "id": "call_status_1",
                    "name": "ops_job_status",
                    "arguments": {"job_id": "job-1001"},
                },
                {
                    "id": "call_status_2",
                    "name": "ops_job_status",
                    "arguments": {"job_id": "job-1002"},
                },
            ],
        }
    ]
    run = harness.ledger.create_run(profile, {"job_id": "job-1001"})
    worker = make_worker(harness, turns, backend=harness.backend, specs=DEMO_CATALOG)
    assert worker.run_once()
    final = harness.ledger.get_run(run.id)
    assert final.status == "failed"
    assert final.error == "tool call budget exhausted"
    assert final.tool_calls == 2
    assert harness.ledger.list_actions(run.id) == []
    assert harness.backend.calls == []


def test_finalization_failure_budget_is_bounded(harness: Harness) -> None:
    profile = make_profile(
        ["ops_job_status"],
        required_facts=["job_status"],
        max_finalization_failures=2,
    )
    turns = [
        {
            "content": "Read once.",
            "tool_calls": [
                {
                    "id": "call_status",
                    "name": "ops_job_status",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        },
        {
            "content": "Submit an unbound report.",
            "tool_calls": [
                {
                    "id": "call_final_bad_1",
                    "name": "submit_final",
                    "arguments": {
                        "summary": "The job failed.",
                        "facts": [
                            {
                                "name": "job_status",
                                "value": "failed",
                                "evidence": {
                                    "evidence_id": "ev_missing",
                                    "pointer": "/status",
                                },
                            }
                        ],
                        "judgments": [],
                        "actions": [],
                    },
                }
            ],
        },
        {
            "content": "Submit another unbound report.",
            "tool_calls": [
                {
                    "id": "call_final_bad_2",
                    "name": "submit_final",
                    "arguments": {
                        "summary": "The job failed.",
                        "facts": [
                            {
                                "name": "job_status",
                                "value": "failed",
                                "evidence": {
                                    "evidence_id": "ev_missing",
                                    "pointer": "/status",
                                },
                            }
                        ],
                        "judgments": [],
                        "actions": [],
                    },
                }
            ],
        },
    ]
    run = harness.ledger.create_run(profile, {"job_id": "job-1001"})
    worker = make_worker(harness, turns, backend=harness.backend, specs=DEMO_CATALOG)
    assert worker.run_once()
    final = harness.ledger.get_run(run.id)
    assert final.status == "failed"
    assert final.error == "final report failed validation too many times"
    assert final.invalid_final_attempts == 2
    assert final.final_report is None
    failures = [
        event for event in harness.ledger.list_events(run.id) if event.type == "finalization_failed"
    ]
    assert len(failures) == 2

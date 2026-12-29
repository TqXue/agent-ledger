from __future__ import annotations

import time

import pytest
from sqlalchemy import update

from agentledger.demo_store import DEMO_CATALOG
from agentledger.engine import Worker
from agentledger.schemas import AgentProfile
from agentledger.storage import runs

from .conftest import Harness, scripted_factory


def profile(*, tools: list[str], facts: list[str] | None = None) -> AgentProfile:
    return AgentProfile(
        id="test-profile",
        version="test-1",
        allowed_tools=tools,
        required_facts=facts if facts is not None else ["job_status"],
        max_model_calls=10,
        max_tool_calls=20,
    )


def worker_for(harness: Harness, turns: list[dict], backend=None) -> Worker:
    return Worker(
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        backend=backend or harness.backend,
        specs=DEMO_CATALOG,
        provider_factory=scripted_factory(turns),
        heartbeat=False,
        lease_seconds=60,
    )


def status_turn(call_id: str) -> dict:
    return {
        "content": "Read the job state.",
        "tool_calls": [
            {
                "id": call_id,
                "name": "ops_job_status",
                "arguments": {"job_id": "job-1001"},
            }
        ],
    }


def final_turn(call_id: str, *, evidence_id: str, status: str = "failed") -> dict:
    return {
        "content": "Submit the evidence-bound report.",
        "tool_calls": [
            {
                "id": call_id,
                "name": "submit_final",
                "arguments": {
                    "summary": "Diagnosis completed.",
                    "facts": [
                        {
                            "name": "job_status",
                            "value": status,
                            "evidence": {
                                "evidence_id": evidence_id,
                                "pointer": "/status",
                            },
                        }
                    ],
                    "judgments": [],
                    "actions": [],
                },
            }
        ],
    }


def test_denied_approval_returns_a_tool_result_and_never_executes(harness: Harness) -> None:
    turns = [
        status_turn("call_status"),
        {
            "content": "Propose retry.",
            "tool_calls": [
                {
                    "id": "call_retry",
                    "name": "change_retry_job",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        },
        final_turn("call_final", evidence_id="ev_call_status"),
    ]
    run = harness.ledger.create_run(
        profile(tools=["ops_job_status", "change_retry_job"]), {"job_id": "job-1001"}
    )
    worker = worker_for(harness, turns)
    assert worker.run_once()
    proposal = next(a for a in harness.ledger.list_actions(run.id) if a.status == "proposed")
    harness.ledger.decide_action(run.id, proposal.id, "deny", actor="test")
    assert worker.run_once()
    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed"
    assert harness.ledger.get_action(run.id, proposal.id).status == "denied"
    assert harness.store.job_status("job-1001")["retries"] == 0
    tool_messages = [m for m in final_run.messages if m["role"] == "tool"]
    assert any(
        m["tool_call_id"] == "call_retry" and "approval_denied" in m["content"]
        for m in tool_messages
    )


def test_input_revision_invalidates_an_approved_but_unexecuted_action(harness: Harness) -> None:
    turns = [
        status_turn("call_status"),
        {
            "content": "Propose retry.",
            "tool_calls": [
                {
                    "id": "call_retry",
                    "name": "change_retry_job",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        },
        status_turn("call_status_2"),
        final_turn("call_final", evidence_id="ev_call_status_2"),
    ]
    run = harness.ledger.create_run(
        profile(tools=["ops_job_status", "change_retry_job"]), {"job_id": "job-1001"}
    )
    worker = worker_for(harness, turns)
    assert worker.run_once()
    proposal = next(a for a in harness.ledger.list_actions(run.id) if a.status == "proposed")
    harness.ledger.decide_action(run.id, proposal.id, "allow", actor="test")
    proposed = harness.ledger.get_run(run.id)
    assert proposed.status == "queued"

    revised = harness.ledger.update_input(
        run.id,
        {"job_id": "job-1001", "operator_note": "do not retry until reviewed"},
        expected_revision=1,
    )
    assert revised.input_revision == 2
    assert harness.ledger.get_action(run.id, proposal.id).status == "invalidated"

    assert worker.run_once()
    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed", final_run.error
    assert final_run.input_revision == 2
    assert final_run.final_report is not None
    assert final_run.final_report["input_revision"] == 2
    assert harness.ledger.get_action(run.id, proposal.id).status == "invalidated"
    assert harness.store.job_status("job-1001")["retries"] == 0
    assert any(
        event.type == "input_revised" and event.payload["new_revision"] == 2
        for event in harness.ledger.list_events(run.id)
    )


def test_request_input_suspends_and_resumes_with_a_new_revision(harness: Harness) -> None:
    turns = [
        {
            "content": "A job identifier is missing.",
            "tool_calls": [
                {
                    "id": "call_ask",
                    "name": "request_input",
                    "arguments": {
                        "question": "Which job should I investigate?",
                        "fields": [{"name": "job_id", "description": "Job id", "required": True}],
                    },
                }
            ],
        },
        status_turn("call_status"),
        final_turn("call_final", evidence_id="ev_call_status"),
    ]
    run = harness.ledger.create_run(profile(tools=["ops_job_status"]), {})
    worker = worker_for(harness, turns)
    assert worker.run_once()
    waiting = harness.ledger.get_run(run.id)
    assert waiting.status == "waiting_input"
    assert waiting.pending_input_request["tool_call_id"] == "call_ask"
    assert waiting.input_revision == 1

    harness.ledger.update_input(run.id, {"job_id": "job-1001"}, expected_revision=1)
    assert worker.run_once()
    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed", final_run.error
    assert final_run.input_revision == 2
    asked = [
        m for m in final_run.messages if m["role"] == "tool" and m.get("tool_call_id") == "call_ask"
    ]
    assert asked and "job-1001" in asked[0]["content"]
    assert final_run.pending_input_request is None


def test_disallowed_write_is_rejected_before_any_action(harness: Harness) -> None:
    turns = [
        {
            "content": "Try a disallowed write.",
            "tool_calls": [
                {
                    "id": "call_retry",
                    "name": "change_retry_job",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        },
        status_turn("call_status"),
        final_turn("call_final", evidence_id="ev_call_status"),
    ]
    run = harness.ledger.create_run(profile(tools=["ops_job_status"]), {"job_id": "job-1001"})
    worker = worker_for(harness, turns)
    assert worker.run_once()
    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed", final_run.error
    assert harness.store.job_status("job-1001")["retries"] == 0
    assert all(
        action.tool_name != "change_retry_job" for action in harness.ledger.list_actions(run.id)
    )
    tool_messages = [m for m in final_run.messages if m["role"] == "tool"]
    denied = [m for m in tool_messages if m["tool_call_id"] == "call_retry"]
    assert denied and "tool_not_allowed" in denied[0]["content"]


def test_fabricated_evidence_is_rejected_and_can_be_repaired(harness: Harness) -> None:
    turns = [
        status_turn("call_status"),
        final_turn("call_final_bad", evidence_id="ev_does_not_exist"),
        final_turn("call_final_good", evidence_id="ev_call_status"),
    ]
    run = harness.ledger.create_run(profile(tools=["ops_job_status"]), {"job_id": "job-1001"})
    worker = worker_for(harness, turns)
    assert worker.run_once()
    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed", final_run.error
    failure_events = [
        event for event in harness.ledger.list_events(run.id) if event.type == "finalization_failed"
    ]
    assert len(failure_events) == 1
    assert any(
        "does not exist in this run" in error for error in failure_events[0].payload["errors"]
    )
    assert final_run.final_report is not None
    assert final_run.final_report["facts"][0]["value"] == "failed"


class SimulatedWorkerDeath(BaseException):
    """Bypass Exception handlers on purpose, like a killed worker process."""


class CrashAfterEffectBackend:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.triggered = False

    def list_tools(self):
        return self.inner.list_tools()

    def call_tool(self, name, arguments):
        result = self.inner.call_tool(name, arguments)
        if name == "change_retry_job" and not self.triggered:
            self.triggered = True
            raise SimulatedWorkerDeath("worker killed after the side effect")
        return result


def test_worker_killed_after_effect_recovers_once_via_reconciliation(harness: Harness) -> None:
    turns = [
        status_turn("call_status"),
        {
            "content": "Propose retry.",
            "tool_calls": [
                {
                    "id": "call_retry",
                    "name": "change_retry_job",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        },
        status_turn("call_status_after"),
        {
            "content": "Submit the refreshed report.",
            "tool_calls": [
                {
                    "id": "call_final",
                    "name": "submit_final",
                    "arguments": {
                        "summary": "The retry requeued the job.",
                        "facts": [
                            {
                                "name": "job_status",
                                "value": "queued",
                                "evidence": {
                                    "evidence_id": "ev_call_status_after",
                                    "pointer": "/status",
                                },
                            }
                        ],
                        "judgments": [],
                        "actions": [
                            {
                                "tool_call_id": "call_retry",
                                "description": "Requeued after approval.",
                            }
                        ],
                    },
                }
            ],
        },
    ]
    run = harness.ledger.create_run(
        profile(tools=["ops_job_status", "change_retry_job"]), {"job_id": "job-1001"}
    )
    first_worker = worker_for(harness, turns, backend=CrashAfterEffectBackend(harness.backend))
    assert first_worker.run_once()
    proposal = next(a for a in harness.ledger.list_actions(run.id) if a.status == "proposed")
    harness.ledger.decide_action(run.id, proposal.id, "allow", actor="test")
    with pytest.raises(SimulatedWorkerDeath):
        first_worker.run_once()

    after_crash = harness.ledger.get_run(run.id)
    assert after_crash.status == "running"
    crashed_action = harness.ledger.get_action(run.id, proposal.id)
    assert crashed_action.status == "executing"
    assert harness.store.job_status("job-1001")["retries"] == 1
    assert crashed_action.error is None

    # The old lease is expired; a new worker reclaims the run.
    with harness.db.engine.begin() as conn:
        conn.execute(
            update(runs).where(runs.c.id == run.id).values(lease_expires_at=time.time() - 1)
        )
    second_worker = worker_for(harness, turns)
    assert second_worker.run_once()
    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed", final_run.error
    assert harness.store.job_status("job-1001")["retries"] == 1
    retry_calls = [call for call in harness.backend.calls if call[0] == "change_retry_job"]
    assert len(retry_calls) == 1
    assert any(event.type == "run_reclaimed" for event in harness.ledger.list_events(run.id))
    action = harness.ledger.get_action(run.id, proposal.id)
    assert action.status == "succeeded"

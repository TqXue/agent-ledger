from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from agentledger.demo_store import DEMO_CATALOG
from agentledger.engine import Worker
from agentledger.models import ScriptedModelProvider
from agentledger.trace import build_trace_bundle, reconstruct_messages
from agentledger.trace_grading import grade_trace_bundle

from .conftest import Harness, load_script, scripted_factory


def make_worker(harness: Harness, turns: list[dict], **kwargs) -> Worker:
    return Worker(
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        backend=harness.backend,
        specs=DEMO_CATALOG,
        provider_factory=scripted_factory(turns),
        heartbeat=False,
        lease_seconds=60,
        **kwargs,
    )


def test_approved_write_is_checkpointed_and_completed(harness: Harness, tmp_path: Path) -> None:
    profile = harness.profile()
    run = harness.ledger.create_run(profile, {"job_id": "job-1001"})
    turns = load_script("triage.json")
    worker = make_worker(harness, turns)

    assert worker.run_once() is True
    waiting = harness.ledger.get_run(run.id)
    assert waiting.status == "waiting_approval"
    actions = harness.ledger.list_actions(run.id)
    proposals = [action for action in actions if action.status == "proposed"]
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.status == "proposed"
    assert proposal.effect == "write"
    assert harness.store.job_status("job-1001")["status"] == "failed"

    decided = harness.ledger.decide_action(run.id, proposal.id, "allow")
    assert decided.status == "approved"
    assert worker.run_once() is True

    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed", final_run.error
    assert final_run.final_report is not None
    facts = {fact["name"]: fact["value"] for fact in final_run.final_report["facts"]}
    assert facts["job_status"] == "queued"
    assert harness.store.job_status("job-1001")["retries"] == 1
    assert harness.store.job_status("job-1001")["status"] == "queued"
    action = harness.ledger.get_action(run.id, proposal.id)
    assert action.status == "succeeded"
    assert action.evidence_id and action.artifact_id

    event_types = [event.type for event in harness.ledger.list_events(run.id)]
    assert "action_proposed" in event_types
    assert "action_decided" in event_types
    assert "action_completed" in event_types
    assert "run_completed" in event_types

    # The scripted provider must continue from the recorded model call count.
    provider = ScriptedModelProvider(turns)
    assert provider._index == 0
    messages = final_run.messages
    assert messages[-1]["role"] == "tool"
    assert messages[-1]["name"] == "submit_final"


def test_trace_events_reconstruct_messages_and_export_artifacts(harness: Harness) -> None:
    profile = harness.profile()
    run = harness.ledger.create_run(profile, {"job_id": "job-1001"})
    turns = load_script("triage.json")
    worker = make_worker(harness, turns)
    assert worker.run_once()
    proposal = next(a for a in harness.ledger.list_actions(run.id) if a.status == "proposed")
    harness.ledger.decide_action(run.id, proposal.id, "allow")
    assert worker.run_once()
    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed", final_run.error

    events = harness.ledger.list_events(run.id)
    reconstructed = reconstruct_messages(events)
    assert reconstructed == final_run.messages
    at_approval = next(event.seq for event in events if event.type == "action_proposed")
    before_approval = reconstruct_messages(events, until_seq=at_approval)
    assert any(
        message.get("tool_calls", [{}])[0].get("name") == "change_retry_job"
        for message in before_approval
        if message.get("tool_calls")
    )

    bundle = build_trace_bundle(harness.ledger, harness.artifacts, run.id)
    assert bundle["schema"] == "agentledger.trace.v1"
    assert len(bundle["events"]) == len(events)
    assert bundle["run"]["final_report"] == final_run.final_report
    assert len(bundle["artifacts"]) >= 6
    assert any(artifact["source"] == "ops_job_status" for artifact in bundle["artifacts"])
    assert grade_trace_bundle(bundle)["passed"] is True
    tampered = deepcopy(bundle)
    tampered["run"]["final_report"]["facts"][0]["value"] = "failed"
    assert grade_trace_bundle(tampered)["passed"] is False

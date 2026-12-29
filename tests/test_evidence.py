from __future__ import annotations

import json

import pytest

from agentledger.evidence import PointerError, resolve_json_pointer, validate_final_draft
from agentledger.ledger import (
    ArtifactRecord,
    EvidenceRecord,
    new_id,
)
from agentledger.schemas import AgentProfile, EvidenceRef, FactField, FinalDraft
from agentledger.storage import utc_now

from .conftest import Harness


def test_json_pointer_handles_escaped_keys_and_arrays() -> None:
    document = {"a/b": {"~key": [{"x": 1}]}}
    assert resolve_json_pointer(document, "/a~1b/~0key/0/x") == 1
    with pytest.raises(PointerError):
        resolve_json_pointer(document, "/missing")
    with pytest.raises(PointerError):
        resolve_json_pointer(document, "/a/b")


def _add_evidence(harness: Harness, run_id: str, *, value: str, evidence_id: str) -> str:
    digest, size, _text = harness.artifacts.put_json({"status": value})
    now = utc_now()
    with harness.ledger.tx(run_id) as tx:
        artifact = ArtifactRecord(
            id=new_id("art"),
            run_id=run_id,
            sha256=digest,
            size=size,
            content_type="application/json",
            source="test",
            revision=tx.run.input_revision,
            created_at=now,
        )
        evidence = EvidenceRecord(
            run_id=run_id,
            id=evidence_id,
            artifact_id=artifact.id,
            artifact_sha256=digest,
            pointer=None,
            revision=tx.run.input_revision,
            tool_call_id="call_test",
            created_at=now,
        )
        tx.add_artifact(artifact)
        tx.add_evidence(evidence)
    return digest


def _draft(evidence_id: str, value: str) -> FinalDraft:
    return FinalDraft(
        summary="Synthetic test.",
        facts=[
            FactField(
                name="job_status",
                value=value,
                evidence=EvidenceRef(evidence_id=evidence_id, pointer="/status"),
            )
        ],
    )


def _profile() -> AgentProfile:
    return AgentProfile(
        id="evidence-test",
        version="1",
        required_facts=["job_status"],
        required_judgments=[],
    )


def test_stale_input_revision_evidence_cannot_complete(harness: Harness) -> None:
    run = harness.ledger.create_run(_profile(), {"job_id": "job-1001"})
    _add_evidence(harness, run.id, value="failed", evidence_id="ev_test")

    def validate(revision: int):
        return validate_final_draft(
            _draft("ev_test", "failed"),
            required_facts=["job_status"],
            required_judgments=[],
            current_revision=revision,
            evidence_lookup=lambda item: harness.ledger.get_evidence(run.id, item),
            artifact_lookup=lambda item: harness.ledger.get_artifact(run.id, item),
            action_lookup=lambda item: None,
            store=harness.artifacts,
        )

    report, errors = validate(1)
    assert errors == [] and report is not None
    assert report["facts"][0]["value"] == "failed"

    harness.ledger.update_input(run.id, {"job_id": "job-1001", "note": "changed"}, 1)
    report, errors = validate(2)
    assert report is None
    assert any("input revision 1" in error for error in errors)


def test_cross_run_evidence_is_rejected(harness: Harness) -> None:
    first = harness.ledger.create_run(_profile(), {"job_id": "job-1001"})
    second = harness.ledger.create_run(_profile(), {"job_id": "job-1002"})
    _add_evidence(harness, first.id, value="failed", evidence_id="ev_test")
    evidence_lookup = {item.id: item for item in harness.ledger.list_evidence(second.id)}.get
    artifact_lookup = {item.id: item for item in harness.ledger.list_artifacts(second.id)}.get
    report, errors = validate_final_draft(
        _draft("ev_test", "failed"),
        required_facts=["job_status"],
        required_judgments=[],
        current_revision=1,
        evidence_lookup=evidence_lookup,
        artifact_lookup=artifact_lookup,
        action_lookup=lambda item: None,
        store=harness.artifacts,
    )
    assert report is None
    assert any("does not exist in this run" in error for error in errors)


def test_fact_value_must_match_the_artifact(harness: Harness) -> None:
    run = harness.ledger.create_run(_profile(), {"job_id": "job-1001"})
    _add_evidence(harness, run.id, value="failed", evidence_id="ev_test")
    report, errors = validate_final_draft(
        _draft("ev_test", "queued"),
        required_facts=["job_status"],
        required_judgments=[],
        current_revision=1,
        evidence_lookup=lambda item: harness.ledger.get_evidence(run.id, item),
        artifact_lookup=lambda item: harness.ledger.get_artifact(run.id, item),
        action_lookup=lambda item: None,
        store=harness.artifacts,
    )
    assert report is None
    assert any("does not exactly match" in error for error in errors)


def test_tampered_artifact_blob_is_rejected(harness: Harness) -> None:
    run = harness.ledger.create_run(_profile(), {"job_id": "job-1001"})
    digest = _add_evidence(harness, run.id, value="failed", evidence_id="ev_test")
    blob = harness.artifacts.objects / digest[:2] / digest
    blob.write_text(json.dumps({"status": "queued"}), encoding="utf-8")
    report, errors = validate_final_draft(
        _draft("ev_test", "failed"),
        required_facts=["job_status"],
        required_judgments=[],
        current_revision=1,
        evidence_lookup=lambda item: harness.ledger.get_evidence(run.id, item),
        artifact_lookup=lambda item: harness.ledger.get_artifact(run.id, item),
        action_lookup=lambda item: None,
        store=harness.artifacts,
    )
    assert report is None
    assert any("hash no longer matches" in error for error in errors)

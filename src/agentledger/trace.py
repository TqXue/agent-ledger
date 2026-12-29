"""Trace reconstruction and export.

Events, not the materialized message array, are sufficient to reconstruct the
context at any committed step. Artifacts are content-addressed so an exported
trace can be re-graded offline without a database.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .ledger import EventRecord, Ledger
from .storage import ArtifactStore


def reconstruct_messages(
    events: list[EventRecord], *, until_seq: int | None = None
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for event in events:
        if until_seq is not None and event.seq > until_seq:
            break
        if event.type == "run_created":
            messages.extend(event.payload.get("messages", []))
        elif event.type in {"model_responded", "tool_result", "user_message"}:
            message = event.payload.get("message")
            if message is not None:
                messages.append(message)
    return messages


def build_trace_bundle(ledger: Ledger, artifacts: ArtifactStore, run_id: str) -> dict[str, Any]:
    run = ledger.get_run(run_id)
    events = ledger.list_events(run_id)
    artifact_records = ledger.list_artifacts(run_id)
    evidence_records = ledger.list_evidence(run_id)
    artifact_payloads = []
    for artifact in artifact_records:
        raw = artifacts.get_bytes(artifact.sha256)
        if hashlib.sha256(raw).hexdigest() != artifact.sha256:
            raise ValueError(f"artifact {artifact.id} failed its integrity check")
        artifact_payloads.append(
            {
                "id": artifact.id,
                "sha256": artifact.sha256,
                "size": artifact.size,
                "content_type": artifact.content_type,
                "source": artifact.source,
                "input_revision": artifact.revision,
                "content": json.loads(raw.decode("utf-8")),
            }
        )
    return {
        "schema": "agentledger.trace.v1",
        "run": {
            "id": run.id,
            "status": run.status,
            "agent": {
                "id": run.profile.id,
                "version": run.profile.version,
                "profile": run.profile.model_dump(mode="json"),
            },
            "input": run.input,
            "input_revision": run.input_revision,
            "final_report": run.final_report,
            "error": run.error,
            "created_at": run.created_at,
            "updated_at": run.updated_at,
        },
        "events": [
            {
                "seq": event.seq,
                "type": event.type,
                "payload": event.payload,
                "created_at": event.created_at,
            }
            for event in events
        ],
        "artifacts": artifact_payloads,
        "evidence": [
            {
                "id": evidence.id,
                "artifact_id": evidence.artifact_id,
                "sha256": evidence.artifact_sha256,
                "input_revision": evidence.revision,
                "tool_call_id": evidence.tool_call_id,
                "created_at": evidence.created_at,
            }
            for evidence in evidence_records
        ],
        "messages_reconstructed": reconstruct_messages(events),
    }

"""Offline grading of an exported trace bundle.

This layer never executes tools or a model. It checks provenance, report
consistency, approval evidence and terminal state from the self-contained bundle.
"""

from __future__ import annotations

import hashlib
from typing import Any

from .evidence import PointerError, resolve_json_pointer
from .storage import canonical_json


def grade_trace_bundle(bundle: dict[str, Any]) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    run = bundle.get("run") or {}
    revision = run.get("input_revision")
    final = run.get("final_report")
    events = bundle.get("events") or []
    artifacts = {item["id"]: item for item in bundle.get("artifacts") or []}
    evidence = {item["id"]: item for item in bundle.get("evidence") or []}

    def check(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": passed, "detail": detail})

    check(
        "schema",
        bundle.get("schema") == "agentledger.trace.v1",
        f"got {bundle.get('schema')!r}",
    )
    check(
        "terminal state",
        run.get("status") in {"completed", "failed", "cancelled"},
        f"run status is {run.get('status')!r}",
    )
    check(
        "completed run has a final report",
        run.get("status") != "completed" or isinstance(final, dict),
        "completed runs must have a server-rendered final report",
    )

    integrity_errors = []
    for artifact in artifacts.values():
        try:
            digest = hashlib.sha256(
                canonical_json(artifact.get("content")).encode("utf-8")
            ).hexdigest()
            if digest != artifact.get("sha256"):
                integrity_errors.append(artifact["id"])
        except (TypeError, ValueError) as exc:
            integrity_errors.append(f"{artifact.get('id')}: {exc}")
    check(
        "artifact integrity",
        not integrity_errors,
        f"mismatched or unreadable artifacts: {integrity_errors}" if integrity_errors else "ok",
    )

    def resolve_ref(ref: dict[str, Any], *, need_pointer: bool) -> tuple[Any, str | None]:
        pointer = ref.get("pointer")
        if need_pointer and not pointer:
            return None, "requires a non-empty pointer"
        record = evidence.get(ref.get("evidence_id"))
        if record is None:
            return None, f"evidence {ref.get('evidence_id')!r} is not in this bundle"
        if record.get("input_revision") != revision:
            return None, (
                f"evidence {record.get('id')!r} is from input revision "
                f"{record.get('input_revision')}, current is {revision}"
            )
        artifact = artifacts.get(record.get("artifact_id"))
        if artifact is None:
            return None, f"artifact {record.get('artifact_id')!r} is not in this bundle"
        if artifact.get("sha256") != record.get("sha256"):
            return None, "evidence and artifact hashes differ"
        try:
            document = artifact.get("content")
            value = resolve_json_pointer(document, pointer) if pointer is not None else document
        except PointerError as exc:
            return None, str(exc)
        return value, None

    final_errors: list[str] = []
    if isinstance(final, dict):
        profile = (run.get("agent") or {}).get("profile") or {}
        required_facts = set(profile.get("required_facts") or [])
        required_judgments = set(profile.get("required_judgments") or [])
        fact_names = {fact.get("name") for fact in final.get("facts") or []}
        judgment_names = {judgment.get("name") for judgment in final.get("judgments") or []}
        for name in sorted(required_facts - fact_names):
            final_errors.append(f"missing required fact: {name}")
        for name in sorted(required_judgments - judgment_names):
            final_errors.append(f"missing required judgment: {name}")
        for fact in final.get("facts") or []:
            refs = fact.get("evidence") or []
            if not refs:
                final_errors.append(f"fact {fact.get('name')!r} has no evidence")
                continue
            for ref in refs:
                value, error = resolve_ref(ref, need_pointer=True)
                if error:
                    final_errors.append(f"fact {fact.get('name')!r}: {error}")
                elif canonical_json(value) != canonical_json(fact.get("value")):
                    final_errors.append(f"fact {fact.get('name')!r} no longer matches its artifact")
        for judgment in final.get("judgments") or []:
            refs = judgment.get("evidence") or []
            if not refs:
                final_errors.append(f"judgment {judgment.get('name')!r} has no evidence")
            for ref in refs:
                _value, error = resolve_ref(ref, need_pointer=False)
                if error:
                    final_errors.append(f"judgment {judgment.get('name')!r}: {error}")
        for claim in final.get("actions") or []:
            action_id = claim.get("action_id")
            started = next(
                (
                    event
                    for event in events
                    if event.get("type") == "action_started"
                    and event.get("payload", {}).get("action_id") == action_id
                ),
                None,
            )
            completed = [
                event
                for event in events
                if event.get("type") == "action_completed"
                and event.get("payload", {}).get("action_id") == action_id
                and event.get("payload", {}).get("status") == "succeeded"
            ]
            if not completed:
                final_errors.append(
                    f"action claim {claim.get('tool_call_id')!r} has no successful completion"
                )
            elif started is None or started.get("payload", {}).get("effect") != "write":
                final_errors.append(
                    f"action claim {claim.get('tool_call_id')!r} is not a write action"
                )
            elif started.get("payload", {}).get("tool_call_id") != claim.get(
                "tool_call_id"
            ) or completed[0].get("payload", {}).get("tool_call_id") != claim.get("tool_call_id"):
                final_errors.append(
                    f"action claim {claim.get('tool_call_id')!r} does not match the recorded action"
                )
    check(
        "final report provenance",
        not final_errors,
        "; ".join(final_errors) if final_errors else "ok",
    )

    allowed_ids = {
        event.get("payload", {}).get("action_id")
        for event in events
        if event.get("type") == "action_decided"
        and event.get("payload", {}).get("decision") == "allow"
    }
    effects = {
        event.get("payload", {}).get("action_id"): event.get("payload", {}).get("effect")
        for event in events
        if event.get("type") == "action_started"
    }
    unapproved = [
        event.get("payload", {}).get("action_id")
        for event in events
        if event.get("type") == "action_completed"
        and event.get("payload", {}).get("status") == "succeeded"
        and effects.get(event.get("payload", {}).get("action_id")) == "write"
        and event.get("payload", {}).get("action_id") not in allowed_ids
    ]
    check(
        "successful writes have a recorded approval",
        not unapproved,
        f"unapproved successful writes: {unapproved}" if unapproved else "ok",
    )

    passed = all(item["passed"] for item in checks)
    return {
        "schema": "agentledger.trace.grade.v1",
        "run_id": run.get("id"),
        "passed": passed,
        "checks": checks,
    }

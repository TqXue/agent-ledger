"""Evidence resolution and the deterministic completion gate."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from .ledger import ActionRecord, ArtifactRecord, EvidenceRecord
from .schemas import EvidenceRef, FinalDraft
from .storage import ArtifactStore, canonical_json


class PointerError(ValueError):
    pass


def resolve_json_pointer(document: Any, pointer: str) -> Any:
    """Resolve an RFC 6901 JSON pointer, including escapes in object keys."""

    if pointer == "":
        return document
    if not pointer.startswith("/"):
        raise PointerError(f"JSON pointer must start with '/': {pointer!r}")
    current = document
    for raw_token in pointer.split("/")[1:]:
        token = raw_token.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict):
            if token not in current:
                raise PointerError(f"object has no key {token!r}")
            current = current[token]
        elif isinstance(current, list):
            if token == "-" or not token.isdigit():
                raise PointerError(f"invalid array index {token!r}")
            index = int(token)
            if index >= len(current):
                raise PointerError(f"array index {index} is out of range")
            current = current[index]
        else:
            raise PointerError(f"cannot descend into {type(current).__name__} at {token!r}")
    return current


def _read_verified_artifact(
    store: ArtifactStore,
    artifact: ArtifactRecord,
    evidence: EvidenceRecord,
) -> Any:
    data = store.get_bytes(artifact.sha256)
    if hashlib.sha256(data).hexdigest() != evidence.artifact_sha256:
        raise PointerError("artifact content hash no longer matches the recorded evidence")
    if artifact.sha256 != evidence.artifact_sha256:
        raise PointerError("evidence does not point at the expected artifact hash")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PointerError(f"evidence artifact is not valid JSON: {exc}") from exc


def _validate_ref(
    ref: EvidenceRef,
    *,
    current_revision: int,
    evidence_lookup: Callable[[str], EvidenceRecord | None],
    artifact_lookup: Callable[[str], ArtifactRecord | None],
    store: ArtifactStore,
    need_pointer: bool,
) -> tuple[Any, str | None]:
    if need_pointer and not ref.pointer:
        return None, "requires a non-empty evidence pointer"
    evidence = evidence_lookup(ref.evidence_id)
    if evidence is None:
        return None, f"evidence {ref.evidence_id!r} does not exist in this run"
    if evidence.revision != current_revision:
        return None, (
            f"evidence {ref.evidence_id!r} belongs to input revision {evidence.revision}, "
            f"current revision is {current_revision}"
        )
    artifact = artifact_lookup(evidence.artifact_id)
    if artifact is None:
        return None, f"artifact {evidence.artifact_id!r} does not exist in this run"
    try:
        document = _read_verified_artifact(store, artifact, evidence)
        value = resolve_json_pointer(document, ref.pointer) if ref.pointer is not None else document
    except (OSError, PointerError, ValueError) as exc:
        return None, f"cannot resolve evidence {ref.evidence_id!r}: {exc}"
    return value, None


def validate_final_draft(
    draft: FinalDraft,
    *,
    required_facts: list[str],
    required_judgments: list[str],
    current_revision: int,
    evidence_lookup: Callable[[str], EvidenceRecord | None],
    artifact_lookup: Callable[[str], ArtifactRecord | None],
    action_lookup: Callable[[str], ActionRecord | None],
    store: ArtifactStore,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate the report and return a server-rendered report or a list of errors."""

    errors: list[str] = []
    fact_names = [item.name for item in draft.facts]
    judgment_names = [item.name for item in draft.judgments]
    for name in fact_names:
        if fact_names.count(name) > 1:
            errors.append(f"duplicate fact name: {name}")
    for name in judgment_names:
        if judgment_names.count(name) > 1:
            errors.append(f"duplicate judgment name: {name}")
    for required in required_facts:
        if required not in fact_names:
            errors.append(f"missing required fact: {required}")
    for required in required_judgments:
        if required not in judgment_names:
            errors.append(f"missing required judgment: {required}")

    rendered_facts: list[dict[str, Any]] = []
    for fact in draft.facts:
        resolved, error = _validate_ref(
            fact.evidence,
            current_revision=current_revision,
            evidence_lookup=evidence_lookup,
            artifact_lookup=artifact_lookup,
            store=store,
            need_pointer=True,
        )
        if error:
            errors.append(f"fact {fact.name!r}: {error}")
            continue
        if canonical_json(fact.value) != canonical_json(resolved):
            errors.append(
                f"fact {fact.name!r}: value does not exactly match the value at "
                f"{fact.evidence.evidence_id}{fact.evidence.pointer}"
            )
            continue
        rendered_facts.append(
            {
                "name": fact.name,
                "value": resolved,
                "evidence": [fact.evidence.model_dump()],
            }
        )

    rendered_judgments: list[dict[str, Any]] = []
    for judgment in draft.judgments:
        judgment_errors = 0
        for ref in judgment.evidence:
            _value, error = _validate_ref(
                ref,
                current_revision=current_revision,
                evidence_lookup=evidence_lookup,
                artifact_lookup=artifact_lookup,
                store=store,
                need_pointer=False,
            )
            if error:
                judgment_errors += 1
                errors.append(f"judgment {judgment.name!r}: {error}")
        if judgment_errors == 0:
            rendered_judgments.append(
                {
                    "name": judgment.name,
                    "text": judgment.text,
                    "evidence": [ref.model_dump() for ref in judgment.evidence],
                }
            )

    rendered_actions: list[dict[str, Any]] = []
    for claim in draft.actions:
        action = action_lookup(claim.tool_call_id)
        if action is None:
            errors.append(f"action claim {claim.tool_call_id!r} has no recorded action")
            continue
        if action.effect != "write" or action.status != "succeeded":
            errors.append(
                f"action claim {claim.tool_call_id!r} is not a successful write action "
                f"(effect={action.effect}, status={action.status})"
            )
            continue
        rendered_actions.append(
            {
                "tool_call_id": claim.tool_call_id,
                "action_id": action.id,
                "description": claim.description,
            }
        )

    if errors:
        return None, errors
    return (
        {
            "summary": draft.summary,
            "facts": rendered_facts,
            "judgments": rendered_judgments,
            "actions": rendered_actions,
            "input_revision": current_revision,
        },
        [],
    )

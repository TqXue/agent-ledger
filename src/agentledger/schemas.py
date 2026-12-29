"""Public, validated data contracts used across the runtime and evaluation harness."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceRef(StrictModel):
    """A reference to evidence recorded for this run."""

    evidence_id: str = Field(min_length=1)
    pointer: str | None = Field(
        default=None,
        description="RFC 6901 JSON pointer into the evidence artifact. Facts require one.",
    )


class FactField(StrictModel):
    name: str = Field(min_length=1)
    value: Any
    evidence: EvidenceRef


class JudgmentField(StrictModel):
    name: str = Field(min_length=1)
    text: str = Field(min_length=1)
    evidence: list[EvidenceRef] = Field(min_length=1)


class ActionClaim(StrictModel):
    tool_call_id: str = Field(min_length=1)
    description: str | None = None


class FinalDraft(StrictModel):
    """The only accepted way to finish a run.

    Critical values are not trusted because the model typed them; they are checked
    against the artifact named by their evidence reference.
    """

    summary: str = Field(min_length=1)
    facts: list[FactField] = Field(default_factory=list)
    judgments: list[JudgmentField] = Field(default_factory=list)
    actions: list[ActionClaim] = Field(default_factory=list)


class InputFieldRequest(StrictModel):
    name: str = Field(min_length=1)
    description: str = ""
    required: bool = True


class RequestInputArgs(StrictModel):
    question: str = Field(min_length=1)
    fields: list[InputFieldRequest] = Field(default_factory=list)


class ArtifactReadArgs(StrictModel):
    artifact_id: str = Field(min_length=1)
    pointer: str | None = None
    max_chars: int = Field(default=4000, ge=200, le=20000)


class ToolCall(StrictModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ModelResponse(StrictModel):
    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, int] = Field(default_factory=dict)


class AgentProfile(StrictModel):
    id: str = Field(min_length=1, max_length=64)
    version: str = Field(min_length=1, max_length=64)
    title: str = ""
    playbook: str = ""
    allowed_tools: list[str] = Field(default_factory=list)
    required_facts: list[str] = Field(default_factory=list)
    required_judgments: list[str] = Field(default_factory=list)
    max_model_calls: int = Field(default=10, ge=1, le=100)
    max_tool_calls: int = Field(default=20, ge=1, le=200)
    max_finalization_failures: int = Field(default=3, ge=1, le=10)

    @field_validator("allowed_tools", "required_facts", "required_judgments")
    @classmethod
    def unique_nonempty(cls, values: list[str]) -> list[str]:
        if any(not item.strip() for item in values):
            raise ValueError("entries must be non-empty")
        if len(values) != len(set(values)):
            raise ValueError("duplicate entries are not allowed")
        return values


Effect = Literal["read", "write"]


class ToolSpec(StrictModel):
    """Server-side tool metadata.

    Effect classification, idempotency and reconciliation are configuration, not
    something the model or an MCP server may claim at call time.
    """

    name: str = Field(min_length=1)
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    effect: Effect = "read"
    idempotent: bool = False
    reconcile_tool: str | None = None
    inject_args: list[str] = Field(default_factory=list)
    exposed: bool = True


class ToolResultModel(StrictModel):
    ok: bool
    result: Any = None
    error: str | None = None
    code: str | None = None


TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})
WAITING_STATES = frozenset({"waiting_approval", "waiting_input", "needs_reconcile"})
ALL_STATES = frozenset(
    {"queued", "running", "waiting_approval", "waiting_input", "needs_reconcile", *TERMINAL_STATES}
)

EXCLUSIVE_TOOL_NAMES = frozenset({"submit_final", "request_input"})

CONTROL_TOOL_NAMES = frozenset({"submit_final", "request_input", "artifact_read"})

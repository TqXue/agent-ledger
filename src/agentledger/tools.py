"""Tool contracts, server-side authorization metadata and the MCP-facing gateway."""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .schemas import (
    AgentProfile,
    ArtifactReadArgs,
    FinalDraft,
    RequestInputArgs,
    ToolSpec,
)
from .storage import canonical_json


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolOutcome:
    ok: bool
    result: Any = None
    error: str | None = None
    code: str | None = None


class ToolBackend(Protocol):
    def list_tools(self) -> list[ToolDefinition]: ...

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome: ...


class ToolConfigurationError(ValueError):
    pass


def _control_definitions() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="submit_final",
            description=(
                "Submit the final evidence-bound report. Must be the only tool call in its turn. "
                "Facts must reference a JSON pointer and match the artifact value; judgments need "
                "current evidence; actions must name successful write tool_call_ids."
            ),
            input_schema=FinalDraft.model_json_schema(),
        ),
        ToolDefinition(
            name="request_input",
            description=(
                "Ask the operator for missing information and suspend the run. Must be the only "
                "tool call in its turn. Do not guess required conditions."
            ),
            input_schema=RequestInputArgs.model_json_schema(),
        ),
        ToolDefinition(
            name="artifact_read",
            description=(
                "Read a bounded slice of an artifact owned by this run. Use a JSON pointer to "
                "inspect fields not visible in the preview."
            ),
            input_schema=ArtifactReadArgs.model_json_schema(),
        ),
    ]


CONTROL_DEFINITIONS = {tool.name: tool for tool in _control_definitions()}


class InMemoryToolBackend:
    """A deterministic backend for tests and offline evaluation."""

    def __init__(
        self,
        tools: list[ToolDefinition],
        handlers: dict[str, Callable[[dict[str, Any]], ToolOutcome]],
    ) -> None:
        self._tools = {tool.name: tool for tool in tools}
        self._handlers = handlers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def list_tools(self) -> list[ToolDefinition]:
        return list(self._tools.values())

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        self.calls.append((name, copy.deepcopy(arguments)))
        handler = self._handlers.get(name)
        if handler is None:
            return ToolOutcome(ok=False, error=f"tool is not registered: {name}", code="not_found")
        return handler(copy.deepcopy(arguments))


class CombinedToolBackend:
    """Route calls across independent MCP servers while keeping names unique."""

    def __init__(self, backends: list[ToolBackend]) -> None:
        self._by_name: dict[str, ToolBackend] = {}
        self._definitions: dict[str, ToolDefinition] = {}
        for backend in backends:
            for tool in backend.list_tools():
                if tool.name in self._by_name:
                    raise ToolConfigurationError(
                        f"duplicate tool name across backends: {tool.name}"
                    )
                self._by_name[tool.name] = backend
                self._definitions[tool.name] = tool

    def list_tools(self) -> list[ToolDefinition]:
        return list(self._definitions.values())

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        backend = self._by_name.get(name)
        if backend is None:
            return ToolOutcome(ok=False, error=f"unknown tool: {name}", code="not_found")
        return backend.call_tool(name, arguments)


@dataclass
class GatewayView:
    """Everything the engine needs for a single run."""

    tools_for_model: list[ToolDefinition]
    allowed: set[str]
    specs: dict[str, ToolSpec]
    definitions: dict[str, ToolDefinition]
    injected: dict[str, list[str]] = field(default_factory=dict)


class ToolGateway:
    """Builds model-facing tools from server-owned contracts.

    A tool needs three independent facts to be usable: it is configured in the
    catalog, it is listed by its backend, and it is allowed by the run profile.
    """

    def __init__(
        self,
        profile: AgentProfile,
        backend: ToolBackend,
        specs: list[ToolSpec],
    ) -> None:
        self.profile = profile
        self.backend = backend
        self._specs = {spec.name: spec for spec in specs}
        if len(self._specs) != len(specs):
            raise ToolConfigurationError("duplicate tool name in tool catalog")
        self._backend_tools = {tool.name: tool for tool in backend.list_tools()}
        self._validate_configuration()

    @property
    def backend_tool_names(self) -> set[str]:
        return set(self._backend_tools)

    def _validate_configuration(self) -> None:
        for name in self.profile.allowed_tools:
            spec = self._specs.get(name)
            if spec is None:
                raise ToolConfigurationError(
                    f"profile {self.profile.id} allows {name}, but it has no server-side contract"
                )
            if not spec.exposed:
                raise ToolConfigurationError(
                    f"profile cannot expose internal tool directly: {name}"
                )
            if name not in self._backend_tools:
                raise ToolConfigurationError(
                    f"profile {self.profile.id} allows {name}, but no backend exposes it"
                )
        for spec in self._specs.values():
            if spec.reconcile_tool and spec.reconcile_tool not in self._specs:
                raise ToolConfigurationError(
                    f"tool {spec.name} points at missing reconcile tool {spec.reconcile_tool}"
                )
            for injected in spec.inject_args:
                if injected != "idempotency_key":
                    raise ToolConfigurationError(
                        f"unsupported injected argument {injected!r} for {spec.name}"
                    )

    def define_model_tools(self) -> list[ToolDefinition]:
        result: list[ToolDefinition] = list(CONTROL_DEFINITIONS.values())
        for name in self.profile.allowed_tools:
            backend_tool = self._backend_tools[name]
            spec = self._specs[name]
            schema = copy.deepcopy(backend_tool.input_schema)
            if spec.inject_args:
                properties = schema.get("properties", {})
                for arg in spec.inject_args:
                    properties.pop(arg, None)
                if "required" in schema:
                    schema["required"] = [
                        item for item in schema["required"] if item not in spec.inject_args
                    ]
            description = backend_tool.description
            if spec.effect == "write":
                description += " This is a write action; it will pause for operator approval."
            result.append(
                ToolDefinition(
                    name=name,
                    description=description,
                    input_schema=schema,
                )
            )
        return result

    def view(self) -> GatewayView:
        specs = {
            name: self._specs[name]
            for name in [*CONTROL_DEFINITIONS, *self.profile.allowed_tools]
            if name in self._specs
        }
        # Control tools are intentionally handled outside the MCP catalog.
        for name in CONTROL_DEFINITIONS:
            specs[name] = ToolSpec(name=name, description="", effect="read")
        definitions = {tool.name: tool for tool in self.define_model_tools()}
        return GatewayView(
            tools_for_model=list(definitions.values()),
            allowed=set(CONTROL_DEFINITIONS) | set(self.profile.allowed_tools),
            specs=specs,
            definitions=definitions,
            injected={name: spec.inject_args for name, spec in specs.items() if spec.inject_args},
        )

    def resolve(self, name: str) -> ToolSpec:
        if name in CONTROL_DEFINITIONS:
            return ToolSpec(name=name, description="", effect="read")
        spec = self._specs.get(name)
        if spec is None:
            raise ToolConfigurationError(f"unknown tool contract: {name}")
        return spec

    def contract_hash(self) -> str:
        """Fingerprint the run's allowed tool contracts.

        An approval is not allowed to silently execute against a different schema
        or effect classification than the one presented to the operator.
        """

        entries = []
        for name in sorted(self.profile.allowed_tools):
            spec = self._specs[name]
            backend_tool = self._backend_tools[name]
            entries.append(
                {
                    "name": name,
                    "effect": spec.effect,
                    "idempotent": spec.idempotent,
                    "reconcile_tool": spec.reconcile_tool,
                    "inject_args": spec.inject_args,
                    "input_schema": backend_tool.input_schema,
                }
            )
        payload = {
            "profile_id": self.profile.id,
            "profile_version": self.profile.version,
            "tools": entries,
        }
        return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()

    def validate_model_arguments(self, name: str, arguments: dict[str, Any]) -> list[str]:
        """Validate the arguments as the model saw them (before injected values)."""

        if name in CONTROL_DEFINITIONS:
            definition = CONTROL_DEFINITIONS[name]
        else:
            if name not in self._backend_tools:
                return [f"tool is not available: {name}"]
            spec = self.resolve(name)
            backend_tool = self._backend_tools[name]
            schema = copy.deepcopy(backend_tool.input_schema)
            if spec.inject_args:
                properties = schema.get("properties", {})
                for arg in spec.inject_args:
                    properties.pop(arg, None)
                if "required" in schema:
                    schema["required"] = [
                        item for item in schema["required"] if item not in spec.inject_args
                    ]
            definition = ToolDefinition(name, backend_tool.description, schema)
        try:
            validator = Draft202012Validator(definition.input_schema)
        except SchemaError as exc:
            return [f"tool schema is invalid: {exc.message}"]
        errors = sorted(validator.iter_errors(arguments), key=lambda item: list(item.path))
        return [
            f"{'/'.join(str(part) for part in error.path) or '<root>'}: {error.message}"
            for error in errors
        ]

    def execution_arguments(
        self,
        name: str,
        arguments: dict[str, Any],
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        args = copy.deepcopy(arguments)
        spec = self.resolve(name)
        for injected in spec.inject_args:
            if injected == "idempotency_key":
                if idempotency_key is None:
                    raise ToolConfigurationError("idempotency key is required for this tool")
                args[injected] = idempotency_key
        return args

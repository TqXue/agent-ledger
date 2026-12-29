"""Model provider adapters: deterministic scripts, recorded turns and OpenAI-compatible HTTP."""

from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

import httpx

from .schemas import ModelResponse, ToolCall
from .tools import ToolDefinition


class ModelProviderError(RuntimeError):
    pass


class ModelProvider(Protocol):
    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolDefinition],
    ) -> ModelResponse: ...


class ScriptedModelProvider:
    """Consume a fixed list of model turns.

    This is the deterministic provider used by tests, offline evaluation and the
    key-free demo. It exercises the real runtime; it does not test model quality.
    """

    def __init__(
        self,
        turns: Sequence[ModelResponse | dict[str, Any]],
        *,
        start_index: int = 0,
    ) -> None:
        self._turns = [
            turn if isinstance(turn, ModelResponse) else ModelResponse.model_validate(turn)
            for turn in turns
        ]
        self._index = start_index

    @classmethod
    def from_file(cls, path: str | Path) -> ScriptedModelProvider:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "turns" not in data:
            raise ModelProviderError("script file must contain a 'turns' list")
        turns = data["turns"]
        if not isinstance(turns, list):
            raise ModelProviderError("'turns' must be a list")
        return cls(turns)

    def clone(self) -> ScriptedModelProvider:
        return ScriptedModelProvider(copy.deepcopy(self._turns))

    def seek(self, index: int) -> None:
        if index < 0 or index > len(self._turns):
            raise ModelProviderError("scripted model seek index is out of range")
        self._index = index

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolDefinition],
    ) -> ModelResponse:
        if self._index >= len(self._turns):
            raise ModelProviderError("scripted model has no remaining turns")
        response = self._turns[self._index]
        self._index += 1
        return response.model_copy(deep=True)


def _provider_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove runtime-only keys and convert to the OpenAI chat-completions shape."""

    converted: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        if role == "assistant":
            item: dict[str, Any] = {
                "role": "assistant",
                "content": message.get("content"),
            }
            tool_calls = message.get("tool_calls") or []
            if tool_calls:
                item["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call.get("arguments", {}), ensure_ascii=False),
                        },
                    }
                    for call in tool_calls
                ]
            converted.append(item)
        elif role == "tool":
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": message["tool_call_id"],
                    "content": message.get("content", ""),
                }
            )
        else:
            converted.append({"role": role, "content": message.get("content", "")})
    return converted


class OpenAICompatibleProvider:
    """A minimal `/chat/completions` adapter with tool calling.

    It is provider-agnostic: point ``base_url`` at any OpenAI-compatible gateway.
    No provider-name-specific branching or hidden reasoning is stored.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_seconds: float = 120.0,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.extra_headers = extra_headers or {}

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[ToolDefinition],
    ) -> ModelResponse:
        if not self.api_key:
            raise ModelProviderError("an API key is required for the OpenAI-compatible provider")
        payload = {
            "model": self.model,
            "messages": _provider_messages(messages),
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema,
                    },
                }
                for tool in tools
            ],
            "tool_choice": "auto",
        }
        headers = {"Authorization": f"Bearer {self.api_key}", **self.extra_headers}
        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPError as exc:
            raise ModelProviderError(f"model request failed: {exc}") from exc
        except ValueError as exc:
            raise ModelProviderError(f"model response was not JSON: {exc}") from exc
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelProviderError("model response did not contain choices[0].message") from exc
        tool_calls: list[ToolCall] = []
        for index, item in enumerate(message.get("tool_calls") or []):
            function = item.get("function") or {}
            raw_arguments = function.get("arguments") or "{}"
            try:
                arguments = (
                    json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
                )
            except json.JSONDecodeError as exc:
                raise ModelProviderError(
                    f"model returned invalid JSON arguments for {function.get('name')}: {exc}"
                ) from exc
            if not isinstance(arguments, dict):
                raise ModelProviderError("model returned non-object tool arguments")
            tool_calls.append(
                ToolCall(
                    id=str(item.get("id") or f"call_{index}"),
                    name=str(function.get("name") or ""),
                    arguments=arguments,
                )
            )
        usage = {
            key: int(value)
            for key, value in (data.get("usage") or {}).items()
            if isinstance(value, int)
        }
        return ModelResponse(
            content=message.get("content"),
            tool_calls=tool_calls,
            finish_reason=data["choices"][0].get("finish_reason"),
            usage=usage,
        )

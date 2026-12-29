from __future__ import annotations

import json

from agentledger.models import OpenAICompatibleProvider
from agentledger.tools import ToolDefinition


def test_openai_compatible_adapter_preserves_tool_protocol(monkeypatch) -> None:
    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "choices": [
                    {
                        "message": {
                            "content": "checking",
                            "tool_calls": [
                                {
                                    "id": "call_next",
                                    "type": "function",
                                    "function": {
                                        "name": "ops_job_status",
                                        "arguments": '{"job_id":"job-1001"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
            }

    def fake_post(url, *, json, headers, timeout):
        captured.update({"url": url, "json": json, "headers": headers, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setattr("agentledger.models.httpx.post", fake_post)
    provider = OpenAICompatibleProvider(
        base_url="https://gateway.example/v1",
        api_key="test-key",
        model="test-model",
    )
    tools = [
        ToolDefinition(
            name="ops_job_status",
            description="Read status",
            input_schema={"type": "object", "properties": {"job_id": {"type": "string"}}},
        )
    ]
    messages = [
        {"role": "user", "content": "investigate"},
        {
            "role": "assistant",
            "content": None,
            "_turn_revision": 1,
            "tool_calls": [
                {
                    "id": "call_previous",
                    "name": "ops_job_status",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_previous",
            "name": "ops_job_status",
            "content": '{"ok": true}',
        },
    ]
    result = provider.complete(messages, tools)

    assert captured["url"] == "https://gateway.example/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-key"
    sent_messages = captured["json"]["messages"]
    assert "_turn_revision" not in sent_messages[1]
    assert json.loads(sent_messages[1]["tool_calls"][0]["function"]["arguments"]) == {
        "job_id": "job-1001"
    }
    assert sent_messages[2]["tool_call_id"] == "call_previous"
    assert captured["json"]["tools"][0]["function"]["name"] == "ops_job_status"
    assert result.tool_calls[0].id == "call_next"
    assert result.tool_calls[0].arguments == {"job_id": "job-1001"}
    assert result.usage["total_tokens"] == 14

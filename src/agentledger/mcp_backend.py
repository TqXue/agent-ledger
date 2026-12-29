"""Synchronous adapter around the official async MCP client."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .tools import ToolBackend, ToolDefinition, ToolOutcome


class MCPToolBackend(ToolBackend):
    """Calls one MCP server using a fresh Streamable HTTP session per operation.

    A fresh short-lived session is a deliberate v0.1 tradeoff: it keeps the worker
    synchronous and makes reconnection behavior obvious. It is not designed for
    high-throughput multi-tenant use.
    """

    def __init__(self, url: str, *, token: str | None = None, timeout: float = 120.0) -> None:
        self.url = url
        self.token = token
        self.timeout = timeout
        self._headers = {"Authorization": f"Bearer {token}"} if token else None

    async def _with_session(self, operation: Any) -> Any:
        async with (
            httpx.AsyncClient(headers=self._headers, timeout=self.timeout) as client,
            streamable_http_client(self.url, http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            return await operation(session)

    def _run(self, operation: Any) -> Any:
        return asyncio.run(self._with_session(operation))

    def list_tools(self) -> list[ToolDefinition]:
        async def operation(session: ClientSession) -> list[ToolDefinition]:
            result = await session.list_tools()
            return [
                ToolDefinition(
                    name=tool.name,
                    description=tool.description or "",
                    input_schema=tool.inputSchema or {"type": "object"},
                )
                for tool in result.tools
            ]

        return self._run(operation)

    @staticmethod
    def _decode_result(result: Any) -> ToolOutcome:
        content = getattr(result, "content", None) or []
        text_parts = [
            part.text
            for part in content
            if getattr(part, "type", None) == "text" and getattr(part, "text", None)
        ]
        joined = "\n".join(text_parts).strip()
        if getattr(result, "isError", False):
            detail = joined or "tool returned an error"
            return ToolOutcome(ok=False, error=detail, code="tool_error")
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            return ToolOutcome(ok=True, result=structured)
        if joined:
            try:
                return ToolOutcome(ok=True, result=json.loads(joined))
            except json.JSONDecodeError:
                return ToolOutcome(ok=True, result={"text": joined})
        return ToolOutcome(ok=True, result=None)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        async def operation(session: ClientSession) -> Any:
            return await session.call_tool(name, arguments=arguments)

        return self._decode_result(self._run(operation))

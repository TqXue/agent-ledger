"""Two real MCP servers over Streamable HTTP: read-only operations and change actions."""

from __future__ import annotations

import hmac
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .demo_store import (
    CHANGE_RETRY_SCHEMA,
    CHANGE_STATUS_SCHEMA,
    OPS_JOB_STATUS_SCHEMA,
    OPS_LOGS_SEARCH_SCHEMA,
    OPS_METRICS_SCHEMA,
    OPS_RUNBOOK_SCHEMA,
    DemoStore,
)


class InternalTokenMiddleware:
    """Small bearer-token gate for internal MCP endpoints.

    The health endpoint stays open. The Compose topology does not publish MCP
    ports, so this token is defence in depth rather than the only boundary.
    """

    def __init__(self, app: ASGIApp, token: str | None) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and self.token:
            path = scope.get("path", "")
            if path not in {"/healthz"}:
                headers = {key.lower(): value for key, value in scope.get("headers", [])}
                if not hmac.compare_digest(
                    headers.get(b"authorization", b""), f"Bearer {self.token}".encode()
                ):
                    response = JSONResponse({"error": "unauthorized"}, status_code=401)
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def _security(allowed_hosts: list[str] | None) -> TransportSecuritySettings:
    if allowed_hosts is None:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
    )


def build_read_app(
    store_path: str,
    *,
    token: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    allowed_hosts: list[str] | None = None,
) -> Starlette:
    store = DemoStore(store_path)
    mcp = FastMCP(
        "agentledger-ops",
        host=host,
        port=port,
        streamable_http_path="/mcp",
        transport_security=_security(allowed_hosts),
    )

    @mcp.tool(name="ops_job_status", description="Read the current state of a job.")
    def ops_job_status(job_id: str) -> dict[str, Any]:
        return store.job_status(job_id)

    @mcp.tool(
        name="ops_logs_search",
        description=(
            "Search synthetic job logs. Returns matching lines with line numbers and a large "
            "context blob for evidence-backed inspection."
        ),
    )
    def ops_logs_search(job_id: str, pattern: str = "") -> dict[str, Any]:
        return store.logs_search(job_id, pattern)

    @mcp.tool(name="ops_metrics", description="Read metrics recorded for a job.")
    def ops_metrics(job_id: str) -> dict[str, Any]:
        return store.metrics(job_id)

    @mcp.tool(name="ops_runbook_lookup", description="Look up relevant versioned runbooks.")
    def ops_runbook_lookup(query: str) -> dict[str, Any]:
        return store.runbook_lookup(query)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "server": "agentledger-ops"})

    app = mcp.streamable_http_app()
    app.add_middleware(InternalTokenMiddleware, token=token)
    return app


def build_change_app(
    store_path: str,
    *,
    token: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8766,
    allowed_hosts: list[str] | None = None,
) -> Starlette:
    store = DemoStore(store_path)
    mcp = FastMCP(
        "agentledger-change",
        host=host,
        port=port,
        streamable_http_path="/mcp",
        transport_security=_security(allowed_hosts),
    )

    @mcp.tool(
        name="change_retry_job",
        description=(
            "Retry a failed, retryable job. Requires an idempotency key; repeated calls with the "
            "same key return the original operation result."
        ),
    )
    def change_retry_job(job_id: str, idempotency_key: str) -> dict[str, Any]:
        return store.retry_job(job_id, idempotency_key)

    @mcp.tool(
        name="change_operation_status",
        description="Internal lookup of an operation by idempotency key.",
    )
    def change_operation_status(idempotency_key: str) -> dict[str, Any]:
        return store.operation_status(idempotency_key)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "server": "agentledger-change"})

    app = mcp.streamable_http_app()
    app.add_middleware(InternalTokenMiddleware, token=token)
    return app


def serve_read(
    store_path: str,
    *,
    host: str,
    port: int,
    token: str | None = None,
    allowed_hosts: list[str] | None = None,
) -> None:
    app = build_read_app(
        store_path,
        token=token,
        host=host,
        port=port,
        allowed_hosts=allowed_hosts,
    )
    uvicorn.run(app, host=host, port=port, log_level="warning")


def serve_change(
    store_path: str,
    *,
    host: str,
    port: int,
    token: str | None = None,
    allowed_hosts: list[str] | None = None,
) -> None:
    app = build_change_app(
        store_path,
        token=token,
        host=host,
        port=port,
        allowed_hosts=allowed_hosts,
    )
    uvicorn.run(app, host=host, port=port, log_level="warning")


__all__ = [
    "CHANGE_RETRY_SCHEMA",
    "CHANGE_STATUS_SCHEMA",
    "OPS_JOB_STATUS_SCHEMA",
    "OPS_LOGS_SEARCH_SCHEMA",
    "OPS_METRICS_SCHEMA",
    "OPS_RUNBOOK_SCHEMA",
    "build_change_app",
    "build_read_app",
    "serve_change",
    "serve_read",
]

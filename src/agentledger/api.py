"""FastAPI control plane: runs, events, human decisions and artifacts.

The API never executes a tool. It only appends to or reads from the ledger, which
the worker drains independently.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .ledger import (
    ActionRecord,
    ConflictError,
    Ledger,
    NotFoundError,
    RunRecord,
)
from .profiles import load_profile
from .schemas import TERMINAL_STATES, AgentProfile
from .settings import Settings
from .storage import ArtifactStore, Database
from .trace import build_trace_bundle


class CreateRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: dict[str, Any] = Field(default_factory=dict)
    agent: str | None = None


class InputUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: dict[str, Any]
    expected_revision: int = Field(ge=1)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["allow", "deny"]
    actor: str = "operator"


class ReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["succeeded", "failed"]
    result: Any | None = None
    actor: str = "operator"


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor: str = "operator"


def action_view(action: ActionRecord) -> dict[str, Any]:
    return {
        "id": action.id,
        "tool_call_id": action.tool_call_id,
        "tool_name": action.tool_name,
        "effect": action.effect,
        "args": action.args,
        "args_hash": action.args_hash,
        "status": action.status,
        "input_revision": action.revision,
        "idempotency_key": action.idempotency_key,
        "rationale": action.rationale,
        "attempts": action.attempts,
        "error": action.error,
        "evidence_id": action.evidence_id,
        "artifact_id": action.artifact_id,
        "resolution": action.resolution,
        "decided_by": action.decided_by,
        "created_at": action.created_at,
        "updated_at": action.updated_at,
    }


def run_view(ledger: Ledger, run: RunRecord) -> dict[str, Any]:
    actions = ledger.list_actions(run.id)
    pending = [
        action_view(action)
        for action in actions
        if action.status in {"proposed", "approved", "executing", "ambiguous"}
    ]
    return {
        "id": run.id,
        "status": run.status,
        "agent": {"id": run.profile.id, "version": run.profile.version},
        "input": run.input,
        "input_revision": run.input_revision,
        "pending_input_request": run.pending_input_request,
        "pending_actions": pending,
        "final_report": run.final_report,
        "error": run.error,
        "counters": {
            "model_calls": run.model_calls,
            "tool_calls": run.tool_calls,
            "invalid_final_attempts": run.invalid_final_attempts,
        },
        "created_at": run.created_at,
        "updated_at": run.updated_at,
    }


def create_app(
    settings: Settings | None = None,
    *,
    ledger: Ledger | None = None,
    artifacts: ArtifactStore | None = None,
    profile: AgentProfile | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    database: Database | None = None
    if ledger is None:
        database = Database(settings.db_path)
        database.initialize()
        ledger = Ledger(database)
    if artifacts is None:
        artifacts = ArtifactStore(settings.artifact_dir)
    if profile is None:
        profile = load_profile(settings.profile_path)

    app = FastAPI(
        title="AgentLedger",
        version="0.1.0",
        description=(
            "A durable, governed, evidence-bound runtime for tool-using agents. "
            "Runs are executed by a separate worker."
        ),
    )
    app.state.settings = settings
    app.state.ledger = ledger
    app.state.artifacts = artifacts
    app.state.profile = profile
    app.state.database = database

    @app.exception_handler(NotFoundError)
    async def _not_found(_request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _conflict(_request: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        if settings.api_token:
            expected = f"Bearer {settings.api_token}"
            if authorization is None or not hmac.compare_digest(
                authorization.encode("utf-8"), expected.encode("utf-8")
            ):
                raise HTTPException(
                    status_code=401,
                    detail="missing or invalid bearer token",
                    headers={"WWW-Authenticate": "Bearer"},
                )

    public = APIRouter()
    api = APIRouter(prefix="/v1", dependencies=[Depends(require_auth)])

    @public.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @api.get("/agents")
    def list_agents() -> list[dict[str, Any]]:
        return [
            {
                "id": profile.id,
                "version": profile.version,
                "title": profile.title,
                "allowed_tools": profile.allowed_tools,
                "required_facts": profile.required_facts,
                "required_judgments": profile.required_judgments,
            }
        ]

    @api.post("/runs", status_code=201)
    def create_run(body: CreateRunRequest) -> dict[str, Any]:
        if body.agent is not None and body.agent != profile.id:
            raise HTTPException(status_code=404, detail=f"unknown agent: {body.agent}")
        run = ledger.create_run(profile, body.input)
        return run_view(ledger, run)

    @api.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        return run_view(ledger, ledger.get_run(run_id))

    @api.get("/runs/{run_id}/events")
    def list_events(run_id: str, after: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
        return [
            {
                "seq": event.seq,
                "type": event.type,
                "payload": event.payload,
                "created_at": event.created_at,
            }
            for event in ledger.list_events(run_id, after)
        ]

    @api.get("/runs/{run_id}/events/stream")
    async def stream_events(
        run_id: str,
        after: int = Query(default=0, ge=0),
    ) -> StreamingResponse:
        ledger.get_run(run_id)

        async def generate() -> AsyncIterator[str]:
            last = after
            while True:
                run = await asyncio.to_thread(ledger.get_run, run_id)
                events = await asyncio.to_thread(ledger.list_events, run_id, last)
                for event in events:
                    last = event.seq
                    payload = {
                        "seq": event.seq,
                        "type": event.type,
                        "payload": event.payload,
                        "created_at": event.created_at,
                    }
                    yield (
                        f"id: {event.seq}\n"
                        f"event: {event.type}\n"
                        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    )
                if run.status in TERMINAL_STATES:
                    yield "event: end\ndata: {}\n\n"
                    break
                await asyncio.sleep(0.2)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @api.put("/runs/{run_id}/input")
    def update_input(run_id: str, body: InputUpdateRequest) -> dict[str, Any]:
        run = ledger.update_input(run_id, body.input, body.expected_revision)
        return run_view(ledger, run)

    @api.post("/runs/{run_id}/actions/{action_id}/decision")
    def decide_action(
        run_id: str,
        action_id: str,
        body: DecisionRequest,
    ) -> dict[str, Any]:
        action = ledger.decide_action(run_id, action_id, body.decision, actor=body.actor)
        return action_view(action)

    @api.post("/runs/{run_id}/actions/{action_id}/reconcile")
    def reconcile_action(
        run_id: str,
        action_id: str,
        body: ReconcileRequest,
    ) -> dict[str, Any]:
        action = ledger.reconcile_action(
            run_id,
            action_id,
            body.outcome,
            result=body.result,
            actor=body.actor,
        )
        return action_view(action)

    @api.post("/runs/{run_id}/cancel")
    def cancel_run(run_id: str, body: CancelRequest | None = None) -> dict[str, Any]:
        actor = body.actor if body else "operator"
        return run_view(ledger, ledger.cancel_run(run_id, actor=actor))

    @api.get("/runs/{run_id}/artifacts/{artifact_id}")
    def get_artifact(run_id: str, artifact_id: str) -> Any:
        artifact = ledger.get_artifact(run_id, artifact_id)
        raw = artifacts.get_bytes(artifact.sha256)
        if hashlib.sha256(raw).hexdigest() != artifact.sha256:
            raise HTTPException(status_code=500, detail="artifact integrity check failed")
        return JSONResponse(
            content={
                "id": artifact.id,
                "run_id": artifact.run_id,
                "sha256": artifact.sha256,
                "size": artifact.size,
                "source": artifact.source,
                "input_revision": artifact.revision,
                "content": json.loads(raw.decode("utf-8")),
            }
        )

    @api.get("/runs/{run_id}/trace")
    def get_trace(run_id: str) -> dict[str, Any]:
        return build_trace_bundle(ledger, artifacts, run_id)

    app.include_router(public)
    app.include_router(api)
    return app

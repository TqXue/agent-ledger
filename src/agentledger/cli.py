"""Command-line entry points for serving, operating, demoing and evaluating runs."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from .api import create_app
from .demo_store import DEMO_CATALOG, DemoStore, DemoToolBackend
from .engine import Worker
from .evaluation import (
    compare_baseline,
    run_suite,
    write_baseline,
    write_reports,
)
from .ledger import Ledger
from .mcp_backend import MCPToolBackend
from .mcp_servers import serve_change, serve_read
from .models import ModelProvider, OpenAICompatibleProvider, ScriptedModelProvider
from .profiles import ProfileError, load_profile
from .settings import Settings
from .storage import ArtifactStore, Database
from .tools import CombinedToolBackend
from .trace import build_trace_bundle
from .trace_grading import grade_trace_bundle

logger = logging.getLogger(__name__)


def _read_json(value: str) -> Any:
    if value.startswith("@"):
        return json.loads(Path(value[1:]).read_text(encoding="utf-8"))
    return json.loads(value)


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False))


def _api_client(settings: Settings) -> httpx.Client:
    headers = {}
    if settings.api_token:
        headers["Authorization"] = f"Bearer {settings.api_token}"
    return httpx.Client(
        base_url=_env("ALEDGER_API_URL", "http://127.0.0.1:8000") or "http://127.0.0.1:8000",
        timeout=30.0,
        headers=headers,
    )


def _env(name: str, default: str | None = None) -> str | None:
    import os

    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _call_api(settings: Settings, method: str, path: str, body: Any = None) -> tuple[bool, Any]:
    try:
        with _api_client(settings) as client:
            response = client.request(method, path, json=body)
    except httpx.HTTPError as exc:
        print(f"API request failed: {exc}", file=sys.stderr)
        return False, None
    if response.is_error:
        print(f"API error {response.status_code}: {response.text}", file=sys.stderr)
        return False, None
    return True, response.json()


def _build_worker_backend(settings: Settings, attempts: int = 30) -> CombinedToolBackend:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            read_backend = MCPToolBackend(settings.read_mcp_url, token=settings.mcp_token)
            change_backend = MCPToolBackend(settings.change_mcp_url, token=settings.mcp_token)
            return CombinedToolBackend([read_backend, change_backend])
        except Exception as exc:  # startup race with Compose health checks
            last_error = exc
            if attempt + 1 < attempts:
                logger.warning("MCP server not ready (%s); retrying", exc)
                time.sleep(1.0)
    assert last_error is not None
    raise last_error


def _scripted_turns(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    turns = data.get("turns")
    if not isinstance(turns, list) or not turns:
        raise ValueError("script file must contain a non-empty turns list")
    ScriptedModelProvider(turns)
    return turns


def _provider_factory(settings: Settings) -> Callable[[Any], ModelProvider]:
    if settings.model_provider == "scripted":
        if settings.script_path is None:
            raise ValueError("ALEDGER_SCRIPT_PATH is required for the scripted provider")
        turns = _scripted_turns(settings.script_path)

        def scripted_factory(run: Any) -> ModelProvider:
            return ScriptedModelProvider(turns, start_index=run.model_calls)

        return scripted_factory
    if settings.model_provider == "openai":
        if not settings.openai_api_key:
            raise ValueError(
                "ALEDGER_OPENAI_API_KEY is required for the OpenAI-compatible provider"
            )

        def openai_factory(_run: Any) -> ModelProvider:
            return OpenAICompatibleProvider(
                base_url=settings.openai_base_url,
                api_key=settings.openai_api_key or "",
                model=settings.openai_model,
            )

        return openai_factory
    raise ValueError(f"unknown model provider: {settings.model_provider}")


def _cmd_serve(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    app = create_app(settings)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def _cmd_init_db(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    database = Database(settings.db_path)
    database.initialize()
    print(f"initialized ledger at {database.path}")
    return 0


def _cmd_worker(_args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    database = Database(settings.db_path)
    database.initialize()
    artifacts = ArtifactStore(settings.artifact_dir)
    backend = _build_worker_backend(settings)
    provider_factory = _provider_factory(settings)
    worker = Worker(
        ledger=Ledger(database),
        artifacts=artifacts,
        backend=backend,
        specs=DEMO_CATALOG,
        provider_factory=provider_factory,
        lease_seconds=settings.worker_lease_seconds,
        heartbeat=True,
    )
    logger.info("worker %s ready", worker.worker_id)
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        return 0
    return 0


def _cmd_mcp_read(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    serve_read(
        args.store_path or str(settings.demo_store_path),
        host=args.host,
        port=args.port or settings.mcp_read_port,
        token=args.token if args.token is not None else settings.mcp_token,
        allowed_hosts=settings.mcp_allowed_hosts,
    )
    return 0


def _cmd_mcp_change(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    serve_change(
        args.store_path or str(settings.demo_store_path),
        host=args.host,
        port=args.port or settings.mcp_change_port,
        token=args.token if args.token is not None else settings.mcp_token,
        allowed_hosts=settings.mcp_allowed_hosts,
    )
    return 0


def _cmd_submit(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    body: dict[str, Any] = {"input": _read_json(args.input)}
    if args.agent:
        body["agent"] = args.agent
    ok, data = _call_api(settings, "POST", "/v1/runs", body)
    if ok:
        _print_json(data)
    return 0 if ok else 1


def _cmd_status(args: argparse.Namespace) -> int:
    ok, data = _call_api(Settings.from_env(), "GET", f"/v1/runs/{args.run_id}")
    if ok:
        _print_json(data)
    return 0 if ok else 1


def _cmd_events(args: argparse.Namespace) -> int:
    ok, data = _call_api(
        Settings.from_env(), "GET", f"/v1/runs/{args.run_id}/events?after={args.after}"
    )
    if ok:
        for event in data:
            _print_json(event)
    return 0 if ok else 1


def _cmd_approve(args: argparse.Namespace) -> int:
    ok, data = _call_api(
        Settings.from_env(),
        "POST",
        f"/v1/runs/{args.run_id}/actions/{args.action_id}/decision",
        {"decision": args.decision, "actor": args.actor},
    )
    if ok:
        _print_json(data)
    return 0 if ok else 1


def _cmd_input(args: argparse.Namespace) -> int:
    ok, data = _call_api(
        Settings.from_env(),
        "PUT",
        f"/v1/runs/{args.run_id}/input",
        {"input": _read_json(args.input), "expected_revision": args.revision},
    )
    if ok:
        _print_json(data)
    return 0 if ok else 1


def _cmd_reconcile(args: argparse.Namespace) -> int:
    body: dict[str, Any] = {"outcome": args.outcome, "actor": args.actor}
    if args.result is not None:
        body["result"] = _read_json(args.result)
    ok, data = _call_api(
        Settings.from_env(),
        "POST",
        f"/v1/runs/{args.run_id}/actions/{args.action_id}/reconcile",
        body,
    )
    if ok:
        _print_json(data)
    return 0 if ok else 1


def _cmd_cancel(args: argparse.Namespace) -> int:
    ok, data = _call_api(
        Settings.from_env(),
        "POST",
        f"/v1/runs/{args.run_id}/cancel",
        {"actor": args.actor},
    )
    if ok:
        _print_json(data)
    return 0 if ok else 1


def _cmd_eval(args: argparse.Namespace) -> int:
    report = run_suite(args.dataset)
    paths = write_reports(report, args.report_dir)
    summary = report["summary"]
    print(
        f"evaluation: {summary['passed']}/{summary['total']} passed "
        f"(task {summary['by_category']['task']['passed']}/"
        f"{summary['by_category']['task']['total']}, security "
        f"{summary['by_category']['security']['passed']}/"
        f"{summary['by_category']['security']['total']})"
    )
    print(f"report: {paths['json']}")
    failed = not summary["all_passed"]
    if failed:
        for case in report["cases"]:
            if case["status"] != "passed":
                print(f"  FAILED {case['id']}: {case['checks']}", file=sys.stderr)
    if args.update_baseline:
        if failed:
            print("refusing to write a baseline containing failing cases", file=sys.stderr)
            return 1
        if not args.baseline:
            print("--update-baseline requires --baseline", file=sys.stderr)
            return 2
        write_baseline(report, args.baseline)
        print(f"baseline updated: {args.baseline}")
        return 0
    if args.baseline:
        issues = compare_baseline(report, args.baseline)
        if issues:
            print("baseline comparison failed:", file=sys.stderr)
            for issue in issues:
                print(f"  - {issue}", file=sys.stderr)
            return 1
        print(f"baseline comparison passed: {args.baseline}")
    return 1 if failed else 0


def _cmd_trace_export(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    database = Database(settings.db_path)
    database.initialize()
    ledger = Ledger(database)
    artifacts = ArtifactStore(settings.artifact_dir)
    bundle = build_trace_bundle(ledger, artifacts, args.run_id)
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote trace bundle ({len(bundle['events'])} events) to {target}")
    return 0


def _cmd_trace_grade(args: argparse.Namespace) -> int:
    bundle = json.loads(Path(args.input).read_text(encoding="utf-8"))
    report = grade_trace_bundle(bundle)
    _print_json(report)
    if args.output:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["passed"] else 1


def _cmd_demo(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    profile_path = Path(args.profile or settings.profile_path)
    profile = load_profile(profile_path)
    script_path = Path(args.script or settings.script_path or "examples/scripts/triage.json")
    turns = _scripted_turns(script_path)
    with tempfile.TemporaryDirectory(prefix="aledger-demo-") as tmp:
        temp = Path(tmp)
        database = Database(temp / "ledger.sqlite")
        database.initialize()
        ledger = Ledger(database)
        artifacts = ArtifactStore(temp / "artifacts")
        store = DemoStore(temp / "demo.sqlite")
        backend = DemoToolBackend(store, lose_next_retry_response=args.lose_response)
        worker = Worker(
            ledger=ledger,
            artifacts=artifacts,
            backend=backend,
            specs=DEMO_CATALOG,
            provider_factory=lambda run: ScriptedModelProvider(turns, start_index=run.model_calls),
            worker_id="demo-worker",
            heartbeat=False,
            lease_seconds=60,
        )
        run = ledger.create_run(profile, {"job_id": "job-1001"})
        print(f"created run {run.id} (profile {profile.id}@{profile.version})")
        for _ in range(40):
            current = ledger.get_run(run.id)
            if current.status in {"completed", "failed", "cancelled"}:
                break
            if current.status == "waiting_approval":
                proposal = next(
                    action for action in ledger.list_actions(run.id) if action.status == "proposed"
                )
                print(
                    "waiting for approval -> auto-approving in demo: "
                    f"{proposal.tool_name} {json.dumps(proposal.args, ensure_ascii=False)} "
                    f"(input_revision={proposal.revision})"
                )
                ledger.decide_action(run.id, proposal.id, "allow", actor="demo-auto-approver")
                continue
            if current.status in {"waiting_input", "needs_reconcile"}:
                print(
                    f"demo cannot continue automatically in state {current.status}", file=sys.stderr
                )
                return 1
            worker.run_once()
        final_run = ledger.get_run(run.id)
        if final_run.status != "completed":
            print(f"demo ended in {final_run.status}: {final_run.error}", file=sys.stderr)
            return 1
        print(f"run completed at input_revision={final_run.input_revision}")
        _print_json(final_run.final_report or {})
        bundle = build_trace_bundle(ledger, artifacts, run.id)
        target = Path(args.output or "out/demo-trace.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"trace bundle: {target}")
        print(f"job state after run: {store.job_status('job-1001')}")
    print("This is a synthetic demo. The real model adapter is opt-in and not used by CI.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aledger",
        description="AgentLedger: durable, governed, evidence-bound agent runtime.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the FastAPI control plane")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=_cmd_serve)

    init_db = sub.add_parser("init-db", help="initialize/migrate the ledger database")
    init_db.set_defaults(func=_cmd_init_db)

    worker = sub.add_parser("worker", help="run the background worker")
    worker.set_defaults(func=_cmd_worker)

    read = sub.add_parser("mcp-read", help="run the MCP read-only operations server")
    read.add_argument("--host", default="127.0.0.1")
    read.add_argument("--port", type=int, default=None)
    read.add_argument("--store-path", default=None)
    read.add_argument("--token", default=None)
    read.set_defaults(func=_cmd_mcp_read)

    change = sub.add_parser("mcp-change", help="run the MCP change-action server")
    change.add_argument("--host", default="127.0.0.1")
    change.add_argument("--port", type=int, default=None)
    change.add_argument("--store-path", default=None)
    change.add_argument("--token", default=None)
    change.set_defaults(func=_cmd_mcp_change)

    submit = sub.add_parser("submit", help="submit a run to the API")
    submit.add_argument("--input", default="{}")
    submit.add_argument("--agent", default=None)
    submit.set_defaults(func=_cmd_submit)

    status = sub.add_parser("status", help="get a run's state and pending actions")
    status.add_argument("run_id")
    status.set_defaults(func=_cmd_status)

    events = sub.add_parser("events", help="list a run's events")
    events.add_argument("run_id")
    events.add_argument("--after", type=int, default=0)
    events.set_defaults(func=_cmd_events)

    approve = sub.add_parser("approve", help="decide a pending write proposal")
    approve.add_argument("run_id")
    approve.add_argument("action_id")
    approve.add_argument("--decision", choices=["allow", "deny"], default="allow")
    approve.add_argument("--actor", default="operator")
    approve.set_defaults(func=_cmd_approve)

    input_cmd = sub.add_parser("input", help="submit a new input revision")
    input_cmd.add_argument("run_id")
    input_cmd.add_argument("--revision", type=int, required=True)
    input_cmd.add_argument("--input", required=True)
    input_cmd.set_defaults(func=_cmd_input)

    reconcile = sub.add_parser("reconcile", help="resolve an ambiguous side effect")
    reconcile.add_argument("run_id")
    reconcile.add_argument("action_id")
    reconcile.add_argument("--outcome", choices=["succeeded", "failed"], required=True)
    reconcile.add_argument("--result", default=None)
    reconcile.add_argument("--actor", default="operator")
    reconcile.set_defaults(func=_cmd_reconcile)

    cancel = sub.add_parser("cancel", help="cancel a non-terminal run")
    cancel.add_argument("run_id")
    cancel.add_argument("--actor", default="operator")
    cancel.set_defaults(func=_cmd_cancel)

    eval_cmd = sub.add_parser("eval", help="run deterministic offline evaluation")
    eval_cmd.add_argument("--dataset", default="examples/datasets/smoke.json")
    eval_cmd.add_argument("--report-dir", default="out/eval")
    eval_cmd.add_argument("--baseline", default=None)
    eval_cmd.add_argument("--update-baseline", action="store_true")
    eval_cmd.set_defaults(func=_cmd_eval)

    trace = sub.add_parser("trace", help="trace operations")
    trace_sub = trace.add_subparsers(dest="trace_command", required=True)
    trace_export = trace_sub.add_parser("export", help="export a trace bundle")
    trace_export.add_argument("--run", dest="run_id", required=True)
    trace_export.add_argument("--output", required=True)
    trace_export.set_defaults(func=_cmd_trace_export)
    trace_grade = trace_sub.add_parser("grade", help="grade an exported trace bundle offline")
    trace_grade.add_argument("--input", required=True)
    trace_grade.add_argument("--output", default=None)
    trace_grade.set_defaults(func=_cmd_trace_grade)

    demo = sub.add_parser("demo", help="run the deterministic key-free synthetic demo")
    demo.add_argument("--profile", default=None)
    demo.add_argument("--script", default=None)
    demo.add_argument("--output", default="out/demo-trace.json")
    demo.add_argument("--lose-response", action="store_true")
    demo.set_defaults(func=_cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=getattr(logging, _env("ALEDGER_LOG_LEVEL", "INFO") or "INFO", logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("alembic").setLevel(logging.WARNING)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ProfileError, ValueError, OSError, httpx.HTTPError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

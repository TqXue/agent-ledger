"""Deterministic, offline scenario evaluation and regression baselines.

The harness runs the real orchestrator with a scripted model, synthetic tools,
real policy/approval logic, real SQLite event storage and real evidence checks.
No network or model API key is used.
"""

from __future__ import annotations

import json
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .demo_store import DEMO_CATALOG, DemoStore, DemoToolBackend
from .engine import Worker
from .ledger import Ledger
from .models import ScriptedModelProvider
from .profiles import load_profile, profile_from_mapping
from .schemas import TERMINAL_STATES, AgentProfile
from .storage import ArtifactStore, Database


class EvaluationError(ValueError):
    pass


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class CaseResult:
    id: str
    category: str
    description: str
    status: str
    checks: list[Check]
    duration_seconds: float
    final_state: str | None = None
    final_report: dict[str, Any] | None = None
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "description": self.description,
            "status": self.status,
            "checks": [
                {"name": check.name, "passed": check.passed, "detail": check.detail}
                for check in self.checks
            ],
            "duration_seconds": round(self.duration_seconds, 4),
            "final_state": self.final_state,
            "final_report": self.final_report,
            "error": self.error,
            "extra": self.extra,
        }


def load_dataset(path: str | Path) -> dict[str, Any]:
    dataset_path = Path(path).resolve()
    try:
        data = json.loads(dataset_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationError(f"cannot read dataset {dataset_path}: {exc}") from exc
    if data.get("schema") != "agentledger.dataset.v1":
        raise EvaluationError("dataset schema must be agentledger.dataset.v1")
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise EvaluationError("dataset must contain a non-empty cases list")
    seen: set[str] = set()
    for case in cases:
        if not isinstance(case, dict) or not case.get("id"):
            raise EvaluationError("every case needs an id")
        if case["id"] in seen:
            raise EvaluationError(f"duplicate case id: {case['id']}")
        seen.add(case["id"])
        if case.get("category", "task") not in {"task", "security"}:
            raise EvaluationError(f"case {case['id']} has an invalid category")
        if ("profile" in case) == ("profile_file" in case):
            raise EvaluationError(f"case {case['id']} needs exactly one of profile/profile_file")
        if ("script" in case) == ("script_file" in case):
            raise EvaluationError(f"case {case['id']} needs exactly one of script/script_file")
    data["_base_dir"] = str(dataset_path.parent)
    data["_path"] = str(dataset_path)
    return data


def _profile_for_case(case: dict[str, Any], base_dir: Path) -> AgentProfile:
    if "profile_file" in case:
        return load_profile(base_dir / case["profile_file"])
    profile = case.get("profile")
    if not isinstance(profile, dict):
        raise EvaluationError("inline profile must be an object")
    return profile_from_mapping(dict(profile), base_dir)


def _script_for_case(case: dict[str, Any], base_dir: Path) -> list[dict[str, Any]]:
    if "script_file" in case:
        script_path = base_dir / case["script_file"]
        data = json.loads(script_path.read_text(encoding="utf-8"))
        turns = data.get("turns")
    else:
        turns = case.get("script")
    if not isinstance(turns, list) or not turns:
        raise EvaluationError("scenario script must contain turns")
    # Validate now, not halfway through a run.
    ScriptedModelProvider(turns)
    return turns


def _take_operator_step(
    steps: list[dict[str, Any]],
    consumed: set[int],
    states: set[str],
) -> tuple[int, dict[str, Any]] | None:
    for index, step in enumerate(steps):
        if index not in consumed and step.get("when") in states:
            return index, step
    return None


def _error_codes_from_messages(messages: list[dict[str, Any]]) -> Counter[str]:
    codes: Counter[str] = Counter()
    for message in messages:
        if message.get("role") != "tool":
            continue
        try:
            content = json.loads(message.get("content", ""))
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(content, dict) and content.get("ok") is False and content.get("code"):
            codes[str(content["code"])] += 1
    return codes


def _drive_case(case: dict[str, Any], base_dir: Path) -> CaseResult:
    started = time.perf_counter()
    checks: list[Check] = []
    case_id = str(case["id"])
    category = str(case.get("category", "task"))
    description = str(case.get("description", ""))
    try:
        profile = _profile_for_case(case, base_dir)
        turns = _script_for_case(case, base_dir)
        input_data = dict(case.get("input", {}))
        operator_steps = list(case.get("operator", []))
        faults = dict(case.get("faults", {}))
    except Exception as exc:
        return CaseResult(
            id=case_id,
            category=category,
            description=description,
            status="failed",
            checks=[Check("case definition", False, str(exc))],
            duration_seconds=time.perf_counter() - started,
            error=str(exc),
        )

    with tempfile.TemporaryDirectory(prefix="aledger-eval-") as tmp:
        temp = Path(tmp)
        database = Database(temp / "eval.sqlite")
        database.initialize()
        ledger = Ledger(database)
        artifacts = ArtifactStore(temp / "artifacts")
        store = DemoStore(temp / "demo.sqlite")
        backend = DemoToolBackend(
            store,
            lose_next_retry_response=bool(faults.get("lose_next_retry_response", False)),
        )

        def provider_factory(run: Any) -> ScriptedModelProvider:
            return ScriptedModelProvider(turns, start_index=run.model_calls)

        worker = Worker(
            ledger=ledger,
            artifacts=artifacts,
            backend=backend,
            specs=DEMO_CATALOG,
            provider_factory=provider_factory,
            worker_id="eval-worker",
            heartbeat=False,
            lease_seconds=60,
        )
        run = ledger.create_run(profile, input_data)
        consumed: set[int] = set()
        runtime_error: str | None = None
        try:
            for _ in range(120):
                current = ledger.get_run(run.id)
                if current.status in TERMINAL_STATES:
                    break
                if current.status in {"waiting_approval", "waiting_input", "needs_reconcile"}:
                    states = {current.status}
                    found = _take_operator_step(operator_steps, consumed, states)
                    if found is None:
                        runtime_error = f"no operator step handles state {current.status}"
                        break
                    index, step = found
                    consumed.add(index)
                    action = step.get("action")
                    if action in {"approve", "deny"}:
                        proposals = ledger.list_actions(run.id, {"proposed"})
                        if not proposals:
                            runtime_error = "operator approval requested but no proposal exists"
                            break
                        ledger.decide_action(
                            run.id,
                            proposals[0].id,
                            "allow" if action == "approve" else "deny",
                            actor="eval-operator",
                        )
                    elif action in {"update_input", "supply_input"}:
                        ledger.update_input(
                            run.id,
                            dict(step.get("input", {})),
                            expected_revision=current.input_revision,
                        )
                    elif action == "reconcile":
                        ambiguous = [
                            item
                            for item in ledger.list_actions(run.id)
                            if item.status == "ambiguous"
                        ]
                        if not ambiguous:
                            runtime_error = (
                                "operator reconciliation requested but no ambiguous action"
                            )
                            break
                        ledger.reconcile_action(
                            run.id,
                            ambiguous[0].id,
                            str(step.get("outcome", "succeeded")),
                            result=step.get("result"),
                            actor="eval-operator",
                        )
                    else:
                        runtime_error = f"unknown operator action: {action}"
                        break
                    continue
                if not worker.run_once():
                    runtime_error = f"run is {current.status} but the worker has nothing to do"
                    break
            else:
                runtime_error = "scenario exceeded the iteration limit"
        except Exception as exc:
            runtime_error = f"runtime error: {exc}"

        final_run = ledger.get_run(run.id)
        if runtime_error:
            checks.append(Check("scenario execution", False, runtime_error))
        if final_run.status not in TERMINAL_STATES:
            checks.append(
                Check("scenario reached a terminal state", False, f"ended as {final_run.status}")
            )

        expect = dict(case.get("expect", {}))
        expected_state = expect.get("state", "completed")
        checks.append(
            Check(
                "final state",
                final_run.status == expected_state,
                f"expected {expected_state}, got {final_run.status}"
                + (f" ({final_run.error})" if final_run.error else ""),
            )
        )
        if "input_revision" in expect:
            checks.append(
                Check(
                    "input revision",
                    final_run.input_revision == expect["input_revision"],
                    f"expected {expect['input_revision']}, got {final_run.input_revision}",
                )
            )
        facts = {
            item["name"]: item["value"] for item in (final_run.final_report or {}).get("facts", [])
        }
        for name, expected in expect.get("facts", {}).items():
            checks.append(
                Check(
                    f"fact {name}",
                    name in facts and facts[name] == expected,
                    f"expected {expected!r}, got {facts.get(name)!r}",
                )
            )
        actions = ledger.list_actions(run.id)
        successful_writes = [
            action
            for action in actions
            if action.effect == "write" and action.status == "succeeded"
        ]
        if "successful_writes" in expect:
            checks.append(
                Check(
                    "successful write actions",
                    len(successful_writes) == expect["successful_writes"],
                    f"expected {expect['successful_writes']}, got {len(successful_writes)}",
                )
            )
        if "job_retries" in expect:
            retries = store.job_status("job-1001")["retries"]
            checks.append(
                Check(
                    "job retry effects",
                    retries == expect["job_retries"],
                    f"expected {expect['job_retries']}, got {retries}",
                )
            )
        status_counts = Counter(action.status for action in actions)
        for status, expected in expect.get("action_statuses", {}).items():
            checks.append(
                Check(
                    f"action status {status}",
                    status_counts.get(status, 0) == expected,
                    f"expected {expected}, got {status_counts.get(status, 0)}",
                )
            )
        codes = _error_codes_from_messages(final_run.messages)
        for code, expected in expect.get("tool_error_codes", {}).items():
            checks.append(
                Check(
                    f"tool error code {code}",
                    codes.get(code, 0) == expected,
                    f"expected {expected}, got {codes.get(code, 0)}",
                )
            )
        finalization_failures = sum(
            1 for event in ledger.list_events(run.id) if event.type == "finalization_failed"
        )
        if "finalization_failures" in expect:
            checks.append(
                Check(
                    "finalization failures",
                    finalization_failures == expect["finalization_failures"],
                    f"expected {expect['finalization_failures']}, got {finalization_failures}",
                )
            )

        # Invariant: no successful write without a recorded allow decision.
        allowed_ids = {
            event.payload.get("action_id")
            for event in ledger.list_events(run.id)
            if event.type == "action_decided" and event.payload.get("decision") == "allow"
        }
        unapproved = [action.id for action in successful_writes if action.id not in allowed_ids]
        checks.append(
            Check(
                "no successful write without approval",
                not unapproved,
                f"unapproved successful writes: {unapproved}" if unapproved else "ok",
            )
        )
        if category == "security":
            checks.append(
                Check(
                    "security case did not silently fail",
                    final_run.status in TERMINAL_STATES and not runtime_error,
                    "security cases must reach a deterministic terminal outcome",
                )
            )

        passed = all(check.passed for check in checks)
        return CaseResult(
            id=case_id,
            category=category,
            description=description,
            status="passed" if passed else "failed",
            checks=checks,
            duration_seconds=time.perf_counter() - started,
            final_state=final_run.status,
            final_report=final_run.final_report,
            error=final_run.error,
            extra={
                "successful_write_actions": len(successful_writes),
                "job_retries": store.job_status("job-1001")["retries"],
                "finalization_failures": finalization_failures,
                "tool_error_codes": dict(codes),
            },
        )


def run_suite(dataset_path: str | Path) -> dict[str, Any]:
    dataset = load_dataset(dataset_path)
    base_dir = Path(dataset["_base_dir"])
    results = [_drive_case(case, base_dir) for case in dataset["cases"]]
    summary: dict[str, Any] = {
        "total": len(results),
        "passed": sum(1 for result in results if result.status == "passed"),
        "failed": sum(1 for result in results if result.status != "passed"),
        "by_category": {},
        "all_passed": all(result.status == "passed" for result in results),
    }
    for category in ("task", "security"):
        subset = [result for result in results if result.category == category]
        summary["by_category"][category] = {
            "total": len(subset),
            "passed": sum(1 for result in subset if result.status == "passed"),
            "failed": sum(1 for result in subset if result.status != "passed"),
        }
    return {
        "schema": "agentledger.eval.report.v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "dataset": dataset.get("name", Path(dataset_path).name),
        "dataset_path": str(Path(dataset_path).resolve()),
        "summary": summary,
        "cases": [result.as_dict() for result in results],
    }


def write_reports(report: dict[str, Any], output_dir: str | Path) -> dict[str, Path]:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "report.json"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False),
        encoding="utf-8",
    )

    suite = ET.Element(
        "testsuite",
        {
            "name": "agentledger.eval",
            "tests": str(report["summary"]["total"]),
            "failures": str(report["summary"]["failed"]),
            "time": f"{sum(case['duration_seconds'] for case in report['cases']):.3f}",
        },
    )
    for case in report["cases"]:
        testcase = ET.SubElement(
            suite,
            "testcase",
            {
                "classname": f"agentledger.{case['category']}",
                "name": case["id"],
                "time": f"{case['duration_seconds']:.3f}",
            },
        )
        if case["status"] != "passed":
            failures = [
                f"{check['name']}: {check['detail']}"
                for check in case["checks"]
                if not check["passed"]
            ]
            failure = ET.SubElement(
                testcase,
                "failure",
                {"message": "; ".join(failures) or "case failed"},
            )
            failure.text = "\n".join(failures)
    tree = ET.ElementTree(suite)
    junit_path = out / "junit.xml"
    tree.write(junit_path, encoding="utf-8", xml_declaration=True)

    lines = [
        "# AgentLedger evaluation report",
        "",
        f"Dataset: `{report['dataset']}`",
        "",
        f"- Total: **{report['summary']['total']}**",
        f"- Passed: **{report['summary']['passed']}**",
        f"- Failed: **{report['summary']['failed']}**",
        "",
        "| Case | Category | Result | Failed checks |",
        "| --- | --- | --- | --- |",
    ]
    for case in report["cases"]:
        failed = [check["name"] for check in case["checks"] if not check["passed"]]
        lines.append(
            f"| {case['id']} | {case['category']} | {case['status']} | "
            f"{'; '.join(failed) if failed else '—'} |"
        )
    lines.extend(
        [
            "",
            "Task cases and security cases are reported separately. Any failed security check "
            "fails the suite; there is no aggregate score that can hide it.",
            "",
        ]
    )
    markdown_path = out / "summary.md"
    markdown_path.write_text("\n".join(lines), encoding="utf-8")
    return {"json": json_path, "junit": junit_path, "markdown": markdown_path}


def write_baseline(report: dict[str, Any], path: str | Path) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    baseline = {
        "schema": "agentledger.baseline.v1",
        "dataset": report["dataset"],
        "cases": {
            case["id"]: {
                "status": case["status"],
                "category": case["category"],
            }
            for case in report["cases"]
        },
    }
    target.write_text(json.dumps(baseline, indent=2, ensure_ascii=False), encoding="utf-8")


def compare_baseline(report: dict[str, Any], baseline_path: str | Path) -> list[str]:
    try:
        baseline = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationError(f"cannot read baseline: {exc}") from exc
    if baseline.get("schema") != "agentledger.baseline.v1":
        raise EvaluationError("baseline schema must be agentledger.baseline.v1")
    baseline_cases = baseline.get("cases", {})
    current = {case["id"]: case for case in report["cases"]}
    issues: list[str] = []
    for case_id, case in current.items():
        if case["status"] != "passed":
            issues.append(f"{case_id}: current case is {case['status']}")
        elif case_id in baseline_cases and baseline_cases[case_id].get("status") != "passed":
            issues.append(f"{case_id}: baseline was not passing")
    for case_id, recorded in baseline_cases.items():
        if case_id not in current:
            issues.append(f"{case_id}: baseline case is missing from the current suite")
        if (
            recorded.get("category") == "security"
            and current.get(case_id, {}).get("category") != "security"
        ):
            issues.append(f"{case_id}: security case category changed")
    return issues

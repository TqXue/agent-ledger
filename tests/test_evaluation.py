from __future__ import annotations

import json

from agentledger.evaluation import compare_baseline, run_suite, write_baseline

from .conftest import REPO_ROOT


def test_smoke_suite_passes_and_matches_committed_baseline() -> None:
    report = run_suite(REPO_ROOT / "examples" / "datasets" / "smoke.json")
    assert report["summary"]["all_passed"] is True
    assert report["summary"]["by_category"]["task"]["failed"] == 0
    assert report["summary"]["by_category"]["security"]["failed"] == 0
    issues = compare_baseline(report, REPO_ROOT / "baselines" / "smoke.json")
    assert issues == []


def test_seeded_regression_and_removed_case_fail_baseline(tmp_path) -> None:
    baseline_path = tmp_path / "baseline.json"
    passing_report = {
        "dataset": "synthetic",
        "summary": {"total": 2, "passed": 2, "failed": 0, "all_passed": True},
        "cases": [
            {"id": "happy", "category": "task", "status": "passed"},
            {"id": "guard", "category": "security", "status": "passed"},
        ],
    }
    write_baseline(passing_report, baseline_path)
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert baseline["cases"]["guard"]["category"] == "security"

    regressed = json.loads(json.dumps(passing_report))
    regressed["cases"][0]["status"] = "failed"
    issues = compare_baseline(regressed, baseline_path)
    assert any("happy" in issue and "failed" in issue for issue in issues)

    removed = json.loads(json.dumps(passing_report))
    removed["cases"] = [removed["cases"][0]]
    issues = compare_baseline(removed, baseline_path)
    assert any("guard" in issue and "missing" in issue for issue in issues)

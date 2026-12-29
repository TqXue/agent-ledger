from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import update

from agentledger.demo_store import DEMO_CATALOG
from agentledger.engine import Worker
from agentledger.schemas import AgentProfile
from agentledger.storage import runs

from .conftest import REPO_ROOT, Harness, scripted_factory


def status_turn(call_id: str) -> dict:
    return {
        "content": "Read the job state.",
        "tool_calls": [
            {
                "id": call_id,
                "name": "ops_job_status",
                "arguments": {"job_id": "job-1001"},
            }
        ],
    }


def main_script() -> list[dict]:
    return [
        status_turn("call_status"),
        {
            "content": "Propose retry.",
            "tool_calls": [
                {
                    "id": "call_retry",
                    "name": "change_retry_job",
                    "arguments": {"job_id": "job-1001"},
                }
            ],
        },
        status_turn("call_status_after"),
        {
            "content": "Submit the refreshed report.",
            "tool_calls": [
                {
                    "id": "call_final",
                    "name": "submit_final",
                    "arguments": {
                        "summary": "The retry requeued the job.",
                        "facts": [
                            {
                                "name": "job_status",
                                "value": "queued",
                                "evidence": {
                                    "evidence_id": "ev_call_status_after",
                                    "pointer": "/status",
                                },
                            }
                        ],
                        "judgments": [],
                        "actions": [
                            {
                                "tool_call_id": "call_retry",
                                "description": "Requeued after approval.",
                            }
                        ],
                    },
                }
            ],
        },
    ]


@pytest.mark.integration
def test_os_process_kill_after_effect_is_recovered_by_a_new_worker(
    harness: Harness, tmp_path: Path
) -> None:
    turns = main_script()
    script_file = tmp_path / "script.json"
    script_file.write_text(json.dumps({"turns": turns}), encoding="utf-8")
    profile = AgentProfile(
        id="os-crash-test",
        version="1",
        allowed_tools=["ops_job_status", "change_retry_job"],
        required_facts=["job_status"],
        required_judgments=[],
    )
    run = harness.ledger.create_run(profile, {"job_id": "job-1001"})
    first_worker = Worker(
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        backend=harness.backend,
        specs=DEMO_CATALOG,
        provider_factory=scripted_factory(turns),
        heartbeat=False,
        lease_seconds=600,
    )
    assert first_worker.run_once()
    proposal = next(a for a in harness.ledger.list_actions(run.id) if a.status == "proposed")
    harness.ledger.decide_action(run.id, proposal.id, "allow", actor="test")

    marker = tmp_path / "effect.marker"
    env = os.environ.copy()
    env.update(
        {
            "ALEDGER_TEST_DB": str(harness.db.path),
            "ALEDGER_TEST_ARTIFACTS": str(harness.artifacts.root),
            "ALEDGER_TEST_STORE": str(harness.store.path),
            "ALEDGER_TEST_SCRIPT": str(script_file),
            "ALEDGER_TEST_MARKER": str(marker),
        }
    )
    process = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "tests" / "helpers" / "crash_worker.py")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not marker.exists():
            if process.poll() is not None:
                pytest.fail(f"crash worker exited early with code {process.returncode}")
            time.sleep(0.1)
        assert marker.exists(), "child worker did not reach the side-effect marker"
        assert harness.store.job_status("job-1001")["retries"] == 1
        action = harness.ledger.get_action(run.id, proposal.id)
        assert action.status == "executing"
        process.kill()
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)

    with harness.db.engine.begin() as conn:
        conn.execute(
            update(runs).where(runs.c.id == run.id).values(lease_expires_at=time.time() - 1)
        )
    recovery_worker = Worker(
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        backend=harness.backend,
        specs=DEMO_CATALOG,
        provider_factory=scripted_factory(turns),
        worker_id="recovery-worker",
        heartbeat=False,
        lease_seconds=600,
    )
    assert recovery_worker.run_once()
    final_run = harness.ledger.get_run(run.id)
    assert final_run.status == "completed", final_run.error
    assert harness.store.job_status("job-1001")["retries"] == 1
    assert any(event.type == "run_reclaimed" for event in harness.ledger.list_events(run.id))

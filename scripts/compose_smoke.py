"""End-to-end smoke test for the HTTP API and worker in Docker Compose.

This intentionally uses only the Python standard library so the Compose job does
not need to install the project. It waits for the deterministic demo run to pause
for approval, approves it, and verifies the completed evidence-bound report.
The synthetic job is mutated by the run, so start Compose with fresh volumes.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

BASE_URL = os.environ.get("ALEDGER_SMOKE_API_URL", "http://127.0.0.1:8000").rstrip("/")
TOKEN = os.environ.get("ALEDGER_API_TOKEN")


def request(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=data,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(req, timeout=20) as response:
        return json.loads(response.read().decode("utf-8"))


def wait_for_api(deadline_seconds: float = 90.0) -> None:
    deadline = time.time() + deadline_seconds
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            if request("GET", "/healthz").get("status") == "ok":
                return
        except Exception as exc:
            last_error = exc
        time.sleep(1.0)
    raise RuntimeError(f"API did not become ready: {last_error}")


def main() -> int:
    wait_for_api()
    run = request("POST", "/v1/runs", {"input": {"job_id": "job-1001"}})
    run_id = run["id"]
    print(f"submitted {run_id}")
    approved: set[str] = set()
    final: dict[str, Any] | None = None
    deadline = time.time() + 60.0
    while time.time() < deadline:
        current = request("GET", f"/v1/runs/{run_id}")
        if current["status"] == "completed":
            final = current
            break
        if current["status"] in {"failed", "cancelled"}:
            raise RuntimeError(f"run {run_id} ended as {current['status']}: {current.get('error')}")
        if current["status"] == "waiting_approval":
            for action in current.get("pending_actions", []):
                if action["status"] == "proposed" and action["id"] not in approved:
                    request(
                        "POST",
                        f"/v1/runs/{run_id}/actions/{action['id']}/decision",
                        {"decision": "allow", "actor": "compose-smoke"},
                    )
                    approved.add(action["id"])
                    print(f"approved {action['tool_name']} ({action['id']})")
        time.sleep(0.5)
    if final is None:
        raise RuntimeError("run did not complete within 60 seconds")
    report = final.get("final_report") or {}
    facts = {fact["name"]: fact["value"] for fact in report.get("facts", [])}
    if facts.get("job_status") != "queued":
        raise RuntimeError(f"unexpected final facts: {facts!r}")
    action_claims = report.get("actions", [])
    if len(action_claims) != 1:
        raise RuntimeError(f"expected one action claim, got {action_claims!r}")
    print(f"completed {run_id}: job_status={facts['job_status']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, urllib.error.URLError) as exc:
        print(f"compose smoke failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from agentledger.demo_store import DemoStore
from agentledger.mcp_backend import MCPToolBackend


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            response = httpx.get(url, timeout=1.0)
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise AssertionError(f"server did not become ready: {url}")


@pytest.mark.integration
def test_real_mcp_round_trip_and_idempotency(tmp_path: Path) -> None:
    store_path = tmp_path / "demo.sqlite"
    token = "test-internal-token"
    read_port = _free_port()
    change_port = _free_port()
    read_code = (
        "from agentledger.mcp_servers import serve_read; "
        f"serve_read({str(store_path)!r}, host='127.0.0.1', port={read_port}, token={token!r})"
    )
    change_code = (
        "from agentledger.mcp_servers import serve_change; "
        f"serve_change({str(store_path)!r}, host='127.0.0.1', port={change_port}, token={token!r})"
    )
    processes = [
        subprocess.Popen([sys.executable, "-c", read_code]),
        subprocess.Popen([sys.executable, "-c", change_code]),
    ]
    try:
        _wait_for(f"http://127.0.0.1:{read_port}/healthz")
        _wait_for(f"http://127.0.0.1:{change_port}/healthz")
        read_backend = MCPToolBackend(f"http://127.0.0.1:{read_port}/mcp", token=token)
        change_backend = MCPToolBackend(f"http://127.0.0.1:{change_port}/mcp", token=token)
        read_names = {tool.name for tool in read_backend.list_tools()}
        assert {
            "ops_job_status",
            "ops_logs_search",
            "ops_metrics",
            "ops_runbook_lookup",
        } <= read_names
        change_names = {tool.name for tool in change_backend.list_tools()}
        assert {"change_retry_job", "change_operation_status"} <= change_names

        status = read_backend.call_tool("ops_job_status", {"job_id": "job-1001"})
        assert status.ok and status.result["status"] == "failed"
        result = change_backend.call_tool(
            "change_retry_job",
            {"job_id": "job-1001", "idempotency_key": "mcp-test-key"},
        )
        assert result.ok and result.result["status"] == "queued"
        replay = change_backend.call_tool(
            "change_retry_job",
            {"job_id": "job-1001", "idempotency_key": "mcp-test-key"},
        )
        assert replay.ok and replay.result == result.result
        assert DemoStore(store_path).job_status("job-1001")["retries"] == 1

        unauthorized = MCPToolBackend(f"http://127.0.0.1:{read_port}/mcp", token="wrong-token")
        with pytest.raises(ExceptionGroup):
            unauthorized.list_tools()
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()

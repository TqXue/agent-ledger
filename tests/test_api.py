from __future__ import annotations

from fastapi.testclient import TestClient

from agentledger.api import create_app
from agentledger.demo_store import DEMO_CATALOG
from agentledger.engine import Worker
from agentledger.settings import Settings

from .conftest import Harness, load_script, scripted_factory


def test_http_api_drives_a_pause_approve_complete_flow(harness: Harness) -> None:
    app = create_app(
        Settings(
            db_path=harness.db.path,
            artifact_dir=harness.artifacts.root,
            profile_path=harness.profile_file,
            demo_store_path=harness.store.path,
        ),
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        profile=harness.profile(),
    )
    turns = load_script("triage.json")
    worker = Worker(
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        backend=harness.backend,
        specs=DEMO_CATALOG,
        provider_factory=scripted_factory(turns),
        heartbeat=False,
        lease_seconds=60,
    )
    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        created = client.post("/v1/runs", json={"input": {"job_id": "job-1001"}})
        assert created.status_code == 201, created.text
        run_id = created.json()["id"]
        assert created.json()["status"] == "queued"

        assert worker.run_once()
        waiting = client.get(f"/v1/runs/{run_id}").json()
        assert waiting["status"] == "waiting_approval"
        assert len(waiting["pending_actions"]) == 1
        proposal = waiting["pending_actions"][0]
        assert proposal["status"] == "proposed"
        assert proposal["args"] == {"job_id": "job-1001"}

        decided = client.post(
            f"/v1/runs/{run_id}/actions/{proposal['id']}/decision",
            json={"decision": "allow", "actor": "pytest"},
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["status"] == "approved"
        assert worker.run_once()

        completed = client.get(f"/v1/runs/{run_id}")
        assert completed.status_code == 200
        data = completed.json()
        assert data["status"] == "completed", data["error"]
        assert data["final_report"]["facts"][0]["value"] == "queued"

        events = client.get(f"/v1/runs/{run_id}/events").json()
        assert events[0]["type"] == "run_created"
        assert any(event["type"] == "run_completed" for event in events)

        artifact_id = data["final_report"]["facts"][0]["evidence"][0]["evidence_id"]
        assert artifact_id.startswith("ev_")
        evidence = harness.ledger.get_evidence(run_id, artifact_id)
        artifact = client.get(f"/v1/runs/{run_id}/artifacts/{evidence.artifact_id}")
        assert artifact.status_code == 200
        assert artifact.json()["content"]["status"] == "queued"


def test_api_revision_conflict_and_optional_bearer_token(harness: Harness) -> None:
    settings = Settings(
        db_path=harness.db.path,
        artifact_dir=harness.artifacts.root,
        profile_path=harness.profile_file,
        demo_store_path=harness.store.path,
        api_token="secret-token",
    )
    app = create_app(
        settings,
        ledger=harness.ledger,
        artifacts=harness.artifacts,
        profile=harness.profile(),
    )
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/v1/agents").status_code == 401
        headers = {"Authorization": "Bearer secret-token"}
        created = client.post(
            "/v1/runs",
            json={"input": {"job_id": "job-1001"}},
            headers=headers,
        )
        assert created.status_code == 201
        run_id = created.json()["id"]
        updated = client.put(
            f"/v1/runs/{run_id}/input",
            json={"input": {"job_id": "job-1001", "note": "revised"}, "expected_revision": 99},
            headers=headers,
        )
        assert updated.status_code == 409

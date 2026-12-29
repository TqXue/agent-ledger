from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from agentledger.demo_store import DemoStore, DemoToolBackend
from agentledger.ledger import Ledger
from agentledger.models import ScriptedModelProvider
from agentledger.profiles import load_profile
from agentledger.storage import ArtifactStore, Database

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = REPO_ROOT / "examples"


def load_script(relative: str) -> list[dict]:
    data = json.loads((EXAMPLES / "scripts" / relative).read_text(encoding="utf-8"))
    return data["turns"]


def scripted_factory(turns: list[dict]) -> Callable[[object], ScriptedModelProvider]:
    def factory(run: object) -> ScriptedModelProvider:
        return ScriptedModelProvider(
            turns,
            start_index=getattr(run, "model_calls", 0),
        )

    return factory


@dataclass
class Harness:
    db: Database
    ledger: Ledger
    artifacts: ArtifactStore
    store: DemoStore
    backend: DemoToolBackend
    profile_file: Path

    def profile(self):
        return load_profile(self.profile_file)


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    db = Database(tmp_path / "ledger.sqlite")
    db.initialize()
    artifacts = ArtifactStore(tmp_path / "artifacts")
    store = DemoStore(tmp_path / "demo.sqlite")
    return Harness(
        db=db,
        ledger=Ledger(db),
        artifacts=artifacts,
        store=store,
        backend=DemoToolBackend(store),
        profile_file=EXAMPLES / "profiles" / "triage.yaml",
    )

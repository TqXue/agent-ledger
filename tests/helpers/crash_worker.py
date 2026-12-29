"""Test helper: a worker process that hangs after a write effect so it can be killed.

Only used by the OS-level crash recovery test. This is intentionally not part of
the application's fault-injection surface.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from agentledger.demo_store import DEMO_CATALOG, DemoStore, DemoToolBackend
from agentledger.engine import Worker
from agentledger.ledger import Ledger
from agentledger.models import ScriptedModelProvider
from agentledger.storage import ArtifactStore, Database


class HangAfterEffectBackend:
    def __init__(self, inner: DemoToolBackend, marker: Path) -> None:
        self.inner = inner
        self.marker = marker

    def list_tools(self):
        return self.inner.list_tools()

    def call_tool(self, name, arguments):
        result = self.inner.call_tool(name, arguments)
        if name == "change_retry_job":
            self.marker.write_text(
                "side effect committed; response not returned\n", encoding="utf-8"
            )
            time.sleep(600)
        return result


def main() -> None:
    database = Database(os.environ["ALEDGER_TEST_DB"])
    database.initialize()
    ledger = Ledger(database)
    artifacts = ArtifactStore(os.environ["ALEDGER_TEST_ARTIFACTS"])
    store = DemoStore(os.environ["ALEDGER_TEST_STORE"])
    turns = json.loads(Path(os.environ["ALEDGER_TEST_SCRIPT"]).read_text(encoding="utf-8"))["turns"]
    worker = Worker(
        ledger=ledger,
        artifacts=artifacts,
        backend=HangAfterEffectBackend(
            DemoToolBackend(store), Path(os.environ["ALEDGER_TEST_MARKER"])
        ),
        specs=DEMO_CATALOG,
        provider_factory=lambda run: ScriptedModelProvider(turns, start_index=run.model_calls),
        worker_id="os-kill-worker",
        heartbeat=False,
        lease_seconds=600,
    )
    worker.run_once()


if __name__ == "__main__":
    main()

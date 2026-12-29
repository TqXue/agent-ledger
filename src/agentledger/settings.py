"""Environment-backed settings shared by the API, worker, CLI and MCP servers."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _hosts(value: str | None) -> list[str] | None:
    if not value:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    db_path: Path
    artifact_dir: Path
    profile_path: Path
    demo_store_path: Path
    api_token: str | None = None
    model_provider: str = "scripted"
    script_path: Path | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_api_key: str | None = None
    openai_model: str = "gpt-4.1-mini"
    read_mcp_url: str = "http://127.0.0.1:8765/mcp"
    change_mcp_url: str = "http://127.0.0.1:8766/mcp"
    mcp_token: str | None = None
    mcp_read_port: int = 8765
    mcp_change_port: int = 8766
    mcp_allowed_hosts: list[str] | None = None
    worker_lease_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            db_path=Path(_env("ALEDGER_DB_PATH", "data/ledger.sqlite") or "data/ledger.sqlite"),
            artifact_dir=Path(_env("ALEDGER_ARTIFACT_DIR", "data/artifacts") or "data/artifacts"),
            profile_path=Path(
                _env("ALEDGER_PROFILE_PATH", "examples/profiles/triage.yaml")
                or "examples/profiles/triage.yaml"
            ),
            demo_store_path=Path(
                _env("ALEDGER_DEMO_STORE_PATH", "data/demo.sqlite") or "data/demo.sqlite"
            ),
            api_token=_env("ALEDGER_API_TOKEN"),
            model_provider=_env("ALEDGER_MODEL_PROVIDER", "scripted") or "scripted",
            script_path=(
                Path(value) if (value := _env("ALEDGER_SCRIPT_PATH")) is not None else None
            ),
            openai_base_url=_env("ALEDGER_OPENAI_BASE_URL", "https://api.openai.com/v1")
            or "https://api.openai.com/v1",
            openai_api_key=_env("ALEDGER_OPENAI_API_KEY"),
            openai_model=_env("ALEDGER_OPENAI_MODEL", "gpt-4.1-mini") or "gpt-4.1-mini",
            read_mcp_url=_env("ALEDGER_READ_MCP_URL", "http://127.0.0.1:8765/mcp")
            or "http://127.0.0.1:8765/mcp",
            change_mcp_url=_env("ALEDGER_CHANGE_MCP_URL", "http://127.0.0.1:8766/mcp")
            or "http://127.0.0.1:8766/mcp",
            mcp_token=_env("ALEDGER_MCP_TOKEN"),
            mcp_read_port=int(_env("ALEDGER_MCP_READ_PORT", "8765") or "8765"),
            mcp_change_port=int(_env("ALEDGER_MCP_CHANGE_PORT", "8766") or "8766"),
            mcp_allowed_hosts=_hosts(_env("ALEDGER_MCP_ALLOWED_HOSTS")),
            worker_lease_seconds=float(_env("ALEDGER_WORKER_LEASE_SECONDS", "30") or "30"),
        )

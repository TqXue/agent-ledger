"""Versioned agent profiles and playbooks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from .schemas import AgentProfile


class ProfileError(ValueError):
    pass


def profile_from_mapping(data: dict[str, Any], base_dir: Path) -> AgentProfile:
    """Load a profile mapping; ``playbook_file`` is resolved relative to ``base_dir``."""

    if "playbook_file" in data:
        if "playbook" in data:
            raise ProfileError("use either playbook or playbook_file, not both")
        playbook_path = (base_dir / str(data.pop("playbook_file"))).resolve()
        try:
            data["playbook"] = playbook_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ProfileError(f"cannot read playbook {playbook_path}: {exc}") from exc
    try:
        return AgentProfile.model_validate(data)
    except ValidationError as exc:
        raise ProfileError(str(exc)) from exc


def load_profile(path: str | Path) -> AgentProfile:
    profile_path = Path(path).resolve()
    try:
        loaded = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ProfileError(f"cannot read profile {profile_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ProfileError(f"invalid YAML in {profile_path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ProfileError(f"profile {profile_path} must be a mapping")
    return profile_from_mapping(loaded, profile_path.parent)


def save_profile(profile: AgentProfile, path: str | Path) -> None:
    """Write a fully-resolved profile (including playbook text), mainly for fixtures."""

    Path(path).write_text(
        yaml.safe_dump(profile.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

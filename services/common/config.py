"""Shared config + secret loading for TwiX services."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml  # PyYAML

ROOT = Path(__file__).resolve().parents[2]
SETTINGS_PATH = ROOT / "config" / "settings.yaml"
ENV_PATH = ROOT / ".env"


def _load_env(path: Path = ENV_PATH) -> None:
    """Minimal .env loader (KEY=VALUE lines) into os.environ. Real env wins."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip())


@lru_cache(maxsize=1)
def settings() -> dict:
    """Parsed settings.yaml, cached for the process lifetime."""
    _load_env()
    with SETTINGS_PATH.open() as f:
        return yaml.safe_load(f)


def secret(name: str) -> str:
    """Required secret from env (.env or real env). Raises if absent."""
    _load_env()
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"missing required secret: {name} (set it in .env)")
    return val

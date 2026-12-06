"""Shared config + secret loading for TwiX services."""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import yaml  # PyYAML

ROOT = Path(__file__).resolve().parents[2]
SETTINGS_PATH = ROOT / "config" / "settings.yaml"
LOCAL_PATH = ROOT / "config" / "settings.local.yaml"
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


def merge(base: dict, extra: dict) -> dict:
    """Deep-merge extra over base; nested dicts merge, everything else replaces."""
    out = dict(base)
    for key, value in extra.items():
        out[key] = merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def base_settings() -> dict:
    with SETTINGS_PATH.open() as f:
        return yaml.safe_load(f)


def local_overrides() -> dict:
    """Operator overrides saved by the dashboard (gitignored); empty when absent."""
    try:
        data = yaml.safe_load(LOCAL_PATH.read_text())
    except FileNotFoundError:
        return {}
    return data if isinstance(data, dict) else {}


def save_overrides(data: dict) -> None:
    """Atomically replace the override file (mode 0600) and drop the cached settings."""
    LOCAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LOCAL_PATH.with_name(LOCAL_PATH.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# Written by the TwiX dashboard. Overrides config/settings.yaml; restart services to apply.\n")
        yaml.safe_dump(data, f, sort_keys=True, allow_unicode=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, LOCAL_PATH)
    settings.cache_clear()


@lru_cache(maxsize=1)
def settings() -> dict:
    """settings.yaml with dashboard overrides applied, cached for the process lifetime."""
    _load_env()
    return merge(base_settings(), local_overrides())


def secret(name: str) -> str:
    """Required secret from env (.env or real env). Raises if absent."""
    _load_env()
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(f"missing required secret: {name} (set it in .env)")
    return val


def extension_primary_id(cfg: dict) -> str | None:
    configured = cfg.get("execution", {}).get("extension_primary_id")
    if configured is not None:
        return str(configured) if re.fullmatch(r"[1-9][0-9]{0,19}", str(configured)) else None
    # Preserve previously verified primary bindings on upgrade.
    try:
        roles = json.loads((ROOT / "data/sessions.json").read_text())
    except (OSError, ValueError):
        return None
    handle = (cfg.get("discovery", {}).get("primary_handle") or "").lstrip("@").lower()
    if isinstance(roles, dict):
        for uid, role in roles.items():
            if isinstance(role, dict) and role.get("role") == "primary" and str(role.get("handle")).lower() == handle:
                return uid
    return None


BROWSER_ENGINES = ("zendriver", "patchright", "cloakbrowser")  # each is also its Python module name
LOOPBACK = ("127.0.0.1", "localhost", "::1")


def browser_engine(cfg: dict) -> str | None:
    """The browser write path's engine; None when the setting names an unknown engine."""
    engine = ((cfg.get("execution") or {}).get("browser") or {}).get("engine") or "zendriver"
    return engine if engine in BROWSER_ENGINES else None


def browser_cdp_url(cfg: dict) -> str | None:
    """The always-on browser's CDP URL, or None to open a browser per action.

    Raises ValueError unless it is a loopback http/ws address with a port: the port controls
    the signed-in primary session, so it must never be reachable from the network.
    """
    url = ((cfg.get("execution") or {}).get("browser") or {}).get("cdp_url")
    if not url:
        return None
    parts = urlsplit(str(url))
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.scheme not in ("http", "ws") or parts.hostname not in LOOPBACK or not port \
            or parts.username or parts.password:
        raise ValueError("execution.browser.cdp_url must be a loopback address such as http://127.0.0.1:9222")
    return f"{parts.scheme}://{parts.netloc}"

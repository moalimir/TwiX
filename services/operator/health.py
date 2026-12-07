"""Read-only health probes shared by the Telegram bot and the desktop dashboard."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from datetime import datetime, timezone

from services.common.config import ROOT, browser_cdp_url, browser_engine, extension_primary_id
from services.common.db import audit_healthy
from services.intelligence import llm, response
from services.operator.executor import BUILTIN_PATHS, write_path
from services.worker import reader

PROBE_TIMEOUT = 5


def _get(url: str, headers: dict | None = None) -> dict:
    import httpx

    # Keep configured endpoints and their authorization headers off environment proxies.
    r = httpx.get(url, headers=headers or {}, timeout=PROBE_TIMEOUT, trust_env=False)
    r.raise_for_status()
    return r.json()


def _ollama_models() -> set[str]:
    names = {m["name"] for m in _get(f"{llm.local_url()}/api/tags").get("models", [])}
    return names | {n.removesuffix(":latest") for n in names}


def _chat_probe(cfg: dict, get=_get, ollama_models=_ollama_models) -> dict:
    options = cfg.get("llm", {})
    provider = llm.resolve_provider(cfg)
    models = {options.get("model", llm.LOCAL_MODEL)}
    critic_cfg = cfg
    if options.get("critic_model"):
        critic_cfg = {**cfg, "llm": {**options, "model": options["critic_model"]}}
    models.add(llm.task_options(critic_cfg, "critic").get("model", llm.LOCAL_MODEL))
    if provider == "gateway":
        for task in ("draft", "screen", "response", "assistant"):
            if task == "assistant" and cfg.get("assistant", {}).get("hosted_planning") is not True:
                continue
            models.add(llm.task_options(cfg, task).get("model", llm.LOCAL_MODEL))
    name = f"Chat models · {provider or 'none'} · {', '.join(sorted(models))}"
    if provider is None:
        return {"name": name, "ok": False, "detail": "No provider resolves. Check llm.provider and its opt-in."}
    try:
        if provider == "ollama":
            ids = ollama_models()
        else:
            url = options["gateway_url"].rstrip("/") if provider == "gateway" else "https://openrouter.ai/api/v1"
            key = os.environ.get("LLM_GATEWAY_API_KEY" if provider == "gateway" else "OPENROUTER_API_KEY")
            ids = {m["id"] for m in get(url + "/models", {"Authorization": f"Bearer {key}"} if key else {}).get("data", [])}
        missing = sorted(models - ids)
        ok = not missing
        detail = "All configured models listed" if ok else "Missing models: " + ", ".join(missing)
        if provider == "gateway" and not key:
            ok, detail = False, detail + ". LLM_GATEWAY_API_KEY is not set"
    except Exception as exc:
        ok, detail = False, f"Unreachable ({type(exc).__name__})"
    return {"name": name, "ok": ok, "detail": detail}


def _ollama_probe(name: str, model: str | None, ollama_models=_ollama_models) -> dict:
    try:
        ok = model in ollama_models()
        detail = "Installed" if ok else "Model not installed in Ollama"
    except Exception as exc:
        ok, detail = False, f"Ollama unreachable ({type(exc).__name__})"
    return {"name": f"{name} · {model}", "ok": ok, "detail": detail}


def burner_handles(path: Path | None = None) -> set[str]:
    """Lower-case discovery burner handles: one Chrome profile folder each."""
    return {name.lower() for name in reader.burners(path or reader.PROFILES)}


def identity_overlap(cfg: dict, handles: set[str] | None = None) -> str | None:
    """Warn when the primary account is also a discovery burner (identity isolation)."""
    primary = (cfg.get("discovery", {}).get("primary_handle") or "").lstrip("@").lower()
    if primary and primary in (burner_handles() if handles is None else handles):
        return (f"@{primary} is both the primary account and a discovery burner. Acceptable for dry-run "
                "tests only: an account always sees its own replies, so visibility audits prove nothing, "
                "and live writes would mix identities.")
    return None


def live_probe(cfg: dict, telegram: bool) -> dict:
    """Say what still blocks live writes: the adapter command and a control surface."""
    execution = cfg.get("execution", {})
    path = write_path({"execution": execution})
    adapter = None
    if path not in BUILTIN_PATHS:
        adapter = "unsupported write path"
    elif not (cfg.get("discovery", {}).get("primary_handle") or "").strip("@ "):
        adapter = "set discovery.primary_handle"
    elif path == "browser" and browser_engine(cfg) is None:
        adapter = "unsupported execution.browser.engine"
    elif path == "browser" and importlib.util.find_spec(browser_engine(cfg)) is None:
        engine = browser_engine(cfg)
        adapter = f"{engine} is missing: pip install -r requirements{'' if engine == 'pydoll' else '-engines'}.txt"
    elif path == "browser" and not _loopback_ok(cfg):
        adapter = "execution.browser.cdp_url must be a loopback address"
    elif path == "extension" and not extension_primary_id(cfg):
        adapter = "set execution.extension_primary_id"
    surface = None if telegram or execution.get("live_without_telegram") is True else \
        "needs Telegram or execution.live_without_telegram: true"
    problems = [p for p in (adapter, surface) if p]
    via = f" via {write_path({'execution': execution})}" if execution else ""
    if execution.get("dry_run") is not False:
        return {"name": "Live writes", "ok": None,
                "detail": f"Off (dry run){via}" + (" · blocked: " + "; ".join(problems) if problems else " · configured")}
    return {"name": "Live writes", "ok": not problems, "detail": "; ".join(problems) or f"On{via}"}


def _loopback_ok(cfg: dict) -> bool:
    try:
        browser_cdp_url(cfg)
        return True
    except ValueError:
        return False


def _burner_probe(path: Path | None = None) -> dict:
    """Signed-in burners as of their last use or check; opens no browser."""
    path = path or reader.PROFILES
    names = reader.burners(path)
    seen = {name: reader.read_status(path / name) for name in names}
    active = sum(1 for status in seen.values() if status.get("status") == "ok")
    detail = f"{active} of {len(names)} discovery burners signed in"
    notes = [f"{name}: X's {status['app']}" + ("" if status.get("write_hooks") in (None, "ok")
                                               else f", write hooks {status['write_hooks']}")
             for name, status in seen.items() if status.get("status") == "ok" and status.get("app")]
    notes += [f"{name}: {status['status']}" for name, status in seen.items() if status.get("status") not in (None, "ok")]
    if notes:
        detail += " (" + "; ".join(notes)[:240] + ")"
    if not names:
        detail = "No discovery burner: Setup → Sign in a discovery burner"
    return {"name": "Discovery burners", "ok": active > 0, "detail": detail}


def _age(stamp: str | None, now: datetime) -> str:
    if not stamp:
        return "never"
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00").replace(" ", "T"))
    minutes = int((now - (when if when.tzinfo else when.replace(tzinfo=timezone.utc))).total_seconds() // 60)
    if minutes < 120:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago" if minutes < 2880 else f"{minutes // 1440} d ago"


def _activity(con, cfg: dict, now: datetime) -> list[dict]:
    ingest = con.execute("SELECT MAX(ingested_at) FROM discovered_posts").fetchone()[0]
    audit = con.execute("SELECT result, sampled_at FROM audit_log WHERE kind='audit_health' "
                        "ORDER BY id DESC LIMIT 1").fetchone()
    card = con.execute("SELECT MAX(delivered_at) FROM review_cards").fetchone()[0]
    poll = cfg.get("discovery", {}).get("list_poll_minutes", 25)
    fresh = ingest is not None and (now - datetime.fromisoformat(ingest).replace(tzinfo=timezone.utc)
                                   ).total_seconds() < poll * 1.5 * 60
    return [
        {"name": "Worker · last discovery write", "ok": fresh, "detail": _age(ingest, now)},
        {"name": "Auditor · last pass", "ok": audit_healthy(con, now),
         "detail": f"{audit[0]} · {_age(audit[1], now)}" if audit else "never"},
        {"name": "Operator · last review card", "ok": None, "detail": _age(card, now)},
    ]


def check(con, cfg: dict, now: datetime | None = None, *, probes: bool = True) -> list[dict]:
    """Return [{name, ok, detail}]; ok is None when there is nothing to judge."""
    now = now or datetime.now(timezone.utc)
    telegram = bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))
    results = [{"name": "Telegram bot", "ok": telegram,
                "detail": "Token and chat configured" if telegram else "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing"},
               live_probe(cfg, telegram)]
    if probes:
        options = cfg.get("llm", {})
        results += [_chat_probe(cfg),
                    _ollama_probe("Embeddings", options.get("embedding_model", "nomic-embed-text"))]
        seed = llm.local_seed_config(cfg)["llm"]
        if seed is not options:  # seeds route to local Ollama
            results.append(_ollama_probe("Local ideation", seed["model"]))
        planner = response.private_config(cfg, cfg.get("assistant", {}).get("hosted_planning") is True)["llm"]
        if cfg.get("assistant", {}).get("enabled") and planner is not options and planner != seed:
            results.append(_ollama_probe("Local planning", planner["model"]))
        results.append(_burner_probe())
        if overlap := identity_overlap(cfg):
            results.append({"name": "Identity isolation", "ok": False, "detail": overlap})
    try:
        return results + _activity(con, cfg, now)
    except Exception as exc:  # a malformed timestamp must not hide the other probes
        return results + [{"name": "Service activity", "ok": False, "detail": f"Unreadable ({type(exc).__name__})"}]


def format_health(results: list[dict]) -> str:
    mark = {True: "OK", False: "FAIL", None: "--"}
    return "\n".join(f"{mark[r['ok']]} · {r['name']} · {r['detail']}" for r in results)

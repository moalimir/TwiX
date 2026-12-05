"""Read-only health probes shared by the Telegram bot and the desktop dashboard."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

from services.common.config import ROOT
from services.common.db import audit_healthy
from services.intelligence import llm

PROBE_TIMEOUT = 5


def _get(url: str, headers: dict | None = None) -> dict:
    import httpx

    # Probes target loopback services, so ignore any proxy settings.
    r = httpx.get(url, headers=headers or {}, timeout=PROBE_TIMEOUT, trust_env=False)
    r.raise_for_status()
    return r.json()


def _ollama_models() -> set[str]:
    names = {m["name"] for m in _get(f"{llm.local_url()}/api/tags").get("models", [])}
    return names | {n.removesuffix(":latest") for n in names}


def _chat_probe(cfg: dict, get=_get, ollama_models=_ollama_models) -> dict:
    options = cfg.get("llm", {})
    provider, model = llm.resolve_provider(cfg), options.get("model")
    name = f"Drafting model · {provider or 'none'} · {model}"
    if provider is None:
        return {"name": name, "ok": False, "detail": "No provider resolves. Check llm.provider and its opt-in."}
    try:
        if provider == "gateway":
            key = os.environ.get("LLM_GATEWAY_API_KEY")
            ids = {m["id"] for m in get(options["gateway_url"].rstrip("/") + "/models",
                                        {"Authorization": f"Bearer {key}"} if key else {}).get("data", [])}
            ok = model in ids
            detail = "Gateway reachable" if ok else "Gateway reachable, but it does not list this model"
            if not key:
                ok, detail = False, "LLM_GATEWAY_API_KEY is not set"
        elif provider == "ollama":
            ok = model in ollama_models()
            detail = "Installed" if ok else "Model not installed in Ollama"
        else:
            ok, detail = bool(os.environ.get("OPENROUTER_API_KEY")), "Hosted provider, key present"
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


def _burner_probe() -> dict:
    try:
        from twscrape import API

        async def info():
            return await API(str(ROOT / "data" / "accounts.db")).pool.accounts_info()

        accounts = asyncio.run(info())
        active = sum(1 for a in accounts if a["active"] and a["logged_in"])
        ok, detail = active > 0, f"{active} of {len(accounts)} discovery sessions active"
    except Exception as exc:
        ok, detail = False, f"Discovery sessions unavailable ({type(exc).__name__})"
    return {"name": "Discovery burners", "ok": ok, "detail": detail}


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
                "detail": "Token and chat configured" if telegram else "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing"}]
    if probes:
        options = cfg.get("llm", {})
        results += [_chat_probe(cfg),
                    _ollama_probe("Embeddings", options.get("embedding_model", "nomic-embed-text")),
                    _ollama_probe("Local ideation", options.get("local_ideation_model", llm.LOCAL_MODEL)),
                    _burner_probe()]
    try:
        return results + _activity(con, cfg, now)
    except Exception as exc:  # a malformed timestamp must not hide the other probes
        return results + [{"name": "Service activity", "ok": False, "detail": f"Unreadable ({type(exc).__name__})"}]


def format_health(results: list[dict]) -> str:
    mark = {True: "OK", False: "FAIL", None: "--"}
    return "\n".join(f"{mark[r['ok']]} · {r['name']} · {r['detail']}" for r in results)

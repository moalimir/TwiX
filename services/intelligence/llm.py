"""LLM provider: local Ollama, OpenRouter, or an OpenAI-compatible gateway, via httpx. Fail-safe.

`complete` returns None on any error so the gate can skip rather than crash. httpx
is imported lazily so the deterministic gate and its tests need no network or dep.

OpenRouter is opt-in for the discovery workflow with public, shareable prompts.
The operator's ideation seeds are always routed to local Ollama.
"""
from __future__ import annotations

import logging
import os
from ipaddress import ip_address
from urllib.parse import urlsplit

from services.common.transport import describe

log = logging.getLogger("twix.intelligence.llm")

OLLAMA_DEFAULT = "http://localhost:11434"
LOCAL_MODEL = "llama3.1"
EFFORTS = ("low", "medium", "high")


def resolve_provider(cfg: dict) -> str | None:
    options = cfg.get("llm", {})
    prov = options.get("provider", "auto")
    if prov == "openrouter":
        if options.get("hosted_public_prompts") is True and os.environ.get("OPENROUTER_API_KEY"):
            return "openrouter"
        return None
    if prov == "gateway":
        # Hosted inference behind a local port still leaves the machine: same opt-in guard.
        if options.get("hosted_public_prompts") is True and options.get("gateway_url"):
            return "gateway"
        return None
    if prov in ("ollama", "auto"):
        return "ollama"
    return None


def available(cfg: dict) -> bool:
    return resolve_provider(cfg) is not None


def local_seed_config(cfg: dict) -> dict:
    options = cfg.get("llm", {})
    # A null local_ideation_model opts operator seeds into the hosted provider.
    if options.get("provider") not in ("openrouter", "gateway") or options.get("local_ideation_model", LOCAL_MODEL) is None:
        return cfg
    return {**cfg, "llm": {**options, "provider": "ollama",
                          "model": options.get("local_ideation_model", LOCAL_MODEL), "critic_model": None}}


def local_url() -> str:
    url = os.environ.get("OLLAMA_HOST", OLLAMA_DEFAULT).rstrip("/")
    host = urlsplit(url)
    if (host.scheme not in ("http", "https") or host.username is not None
            or host.query or host.fragment or not host.hostname
            or (host.hostname != "localhost" and not ip_address(host.hostname).is_loopback)):
        raise ValueError("Ollama host must be local")
    return url


def task_options(cfg: dict, task: str | None) -> dict:
    """Gateway model and reasoning effort for one kind of work (llm.gateway_tasks).

    Only the gateway uses these: its model IDs mean nothing to Ollama, and a seed or
    private preview that was routed to Ollama keeps its local model.
    """
    options = cfg.get("llm", {})
    if resolve_provider(cfg) != "gateway":
        return options
    chosen = (options.get("gateway_tasks") or {}).get(task) or {}
    merged = {**options}
    if isinstance(chosen.get("model"), str) and chosen["model"].strip():
        merged["model"] = chosen["model"].strip()
    if chosen.get("effort") in EFFORTS:
        merged["reasoning_effort"] = chosen["effort"]
    return merged


def complete(prompt: str, cfg: dict, system: str | None = None, task: str | None = None) -> str | None:
    provider = resolve_provider(cfg)
    if provider is None:
        log.warning("no LLM provider configured — skipping generation")
        return None
    options = task_options(cfg, task)
    model = options.get("model", LOCAL_MODEL)
    try:
        import httpx

        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        if provider == "openrouter":
            r = httpx.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"},
                json={"model": model, "messages": messages},
                timeout=60,
            )
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"]
        elif provider == "gateway":
            base = cfg.get("llm", {}).get("gateway_url", "").rstrip("/")
            headers = {}
            key = os.environ.get("LLM_GATEWAY_API_KEY")
            if key:
                headers["Authorization"] = f"Bearer {key}"
            body = {"model": model, "messages": messages}
            if options.get("reasoning_effort") in EFFORTS:
                body["reasoning_effort"] = options["reasoning_effort"]
            r = httpx.post(
                f"{base}/chat/completions",
                headers=headers,
                json=body,
                timeout=120,
            )
            r.raise_for_status()
            content = r.json()["choices"][0]["message"]["content"]
        else:
            r = httpx.post(
                f"{local_url()}/api/chat",
                json={"model": model, "messages": messages, "stream": False},
                timeout=120,
                trust_env=False,
            )
            r.raise_for_status()
            content = r.json()["message"]["content"]
        return content if isinstance(content, str) else None
    except Exception as e:  # network, auth, parse — fail safe
        log.warning("LLM call failed (%s, %s)", provider, describe(e))
        return None

"""LLM provider: local Ollama or OpenRouter, via httpx. Fail-safe.

`complete` returns None on any error so the gate can skip rather than crash. httpx
is imported lazily so the deterministic gate and its tests need no network or dep.

Privacy: OpenRouter sends the prompt (including scraped post text) to an external
service — the operator opts into that by setting a provider/key. Only public post
content is ever sent; never operator PII.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger("twix.intelligence.llm")

OLLAMA_DEFAULT = "http://localhost:11434"


def resolve_provider(cfg: dict) -> str | None:
    prov = cfg.get("llm", {}).get("provider", "auto")
    has_key = bool(os.environ.get("OPENROUTER_API_KEY"))
    if prov == "openrouter" or (prov == "auto" and has_key):
        return "openrouter" if has_key else None
    if prov in ("ollama", "auto"):
        return "ollama"
    return None


def available(cfg: dict) -> bool:
    return resolve_provider(cfg) is not None


def complete(prompt: str, cfg: dict, system: str | None = None) -> str | None:
    provider = resolve_provider(cfg)
    if provider is None:
        log.warning("no LLM provider configured — skipping generation")
        return None
    model = cfg.get("llm", {}).get("model", "llama3.1")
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
            return r.json()["choices"][0]["message"]["content"]
        # ollama
        host = os.environ.get("OLLAMA_HOST", OLLAMA_DEFAULT)
        r = httpx.post(
            f"{host}/api/chat",
            json={"model": model, "messages": messages, "stream": False},
            timeout=120,
        )
        r.raise_for_status()
        return r.json()["message"]["content"]
    except Exception as e:  # network, auth, parse — fail safe
        log.warning("LLM call failed (%s): %s", provider, e)
        return None

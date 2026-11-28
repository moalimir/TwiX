"""Stage 2 independent critic (optional, config-gated).

Returns (overall_score, injection_suspected). When the critic is disabled or no LLM
is available, returns (None, False) — the gate then treats the draft as Tier 3.
"""
from __future__ import annotations

import json
import logging
import re

from services.intelligence import llm
from services.intelligence.drafter import _load, thread_text

log = logging.getLogger("twix.intelligence.critic")

_JSON = re.compile(r"\{.*\}", re.DOTALL)


def _parse(text: str | None) -> tuple[float | None, bool]:
    if not text:
        return None, False
    m = _JSON.search(text)
    if not m:
        return None, False
    try:
        data = json.loads(m.group(0))
        return float(data.get("overall")), bool(data.get("injection_suspected", False))
    except (ValueError, TypeError):
        return None, False


def score(draft_text: str, row: dict, cfg: dict) -> tuple[float | None, bool]:
    if not cfg["gate"].get("critic_enabled") or not llm.available(cfg):
        return None, False
    prompt = (f"{_load('critic.md')}\n\nTHREAD:\n{thread_text(row)}\n\nCANDIDATE REPLY:\n{draft_text}")
    return _parse(llm.complete(prompt, cfg))

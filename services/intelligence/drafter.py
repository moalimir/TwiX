"""Draft generation: fill the fenced drafter prompt, call the LLM, parse candidates.

Thread content is injected only inside the untrusted-data fence defined in
config/prompts/drafter.md (see the injection screen in gate.py).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from services.intelligence import llm

log = logging.getLogger("twix.intelligence.drafter")

PROMPTS = Path(__file__).resolve().parents[2] / "config" / "prompts"


def _load(name: str) -> str:
    return (PROMPTS / name).read_text()


def thread_text(row: dict) -> str:
    """Render parent + top replies as plain lines for the fenced prompt."""
    lines = [f"@{row.get('author_handle')}: {row.get('text') or ''}"]
    for r in json.loads(row.get("top_replies") or "[]"):
        lines.append(f"@{r.get('handle')}: {r.get('text') or ''}")
    return "\n".join(lines)


def build_prompt(row: dict) -> str:
    tmpl = _load("drafter.md")
    persona = _load("persona_examples.md")
    learned = PROMPTS / "persona_learned.md"          # auto-generated from top performers
    if learned.exists():
        persona += "\n\n" + learned.read_text()
    return (tmpl
            .replace("{parent_and_replies}", thread_text(row))
            .replace("{persona_examples}", persona))


def parse_candidates(text: str | None, max_candidates: int = 3) -> list[str]:
    if not text:
        return []
    if text.strip().upper().startswith("SKIP"):
        return []
    out: list[str] = []
    for line in text.strip().splitlines():
        line = line.strip().lstrip("-*0123456789.) ").strip().strip('"')
        if line and line.upper() != "SKIP":
            out.append(line)
    return out[:max_candidates]


def draft(row: dict, cfg: dict) -> list[str]:
    if not llm.available(cfg):
        return []
    out = llm.complete(build_prompt(row), cfg)
    return parse_candidates(out, cfg.get("llm", {}).get("max_candidates", 3))

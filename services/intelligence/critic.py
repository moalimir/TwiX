"""Required source and risk screening plus the optional Stage 2 quality critic."""
from __future__ import annotations

import json
from dataclasses import dataclass

from services.intelligence import llm
from services.intelligence.drafter import Draft, load_prompt, fenced_data, thread_data
from services.intelligence.ranker import HEADS

PROBABILITIES = (*HEADS, "reply_engaged_by_author")


@dataclass(frozen=True)
class Screen:
    on_topic: bool
    grounded: bool
    injection_suspected: bool
    probabilities: dict[str, float]


def _object(text: str | None) -> dict:
    if isinstance(text, str) and text:
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except (ValueError, RecursionError):
            pass
    return {}


def _evaluation_prompt(row: dict, candidate: str | dict) -> str:
    return "\n\n".join((fenced_data("Source", thread_data(row)), fenced_data("Candidate", candidate)))


def screen(draft: Draft, row: dict, cfg: dict) -> Screen | None:
    prompt = _evaluation_prompt(row, {"action_type": draft.action_type, "parts": draft.parts})
    data = _object(llm.complete(prompt, cfg, system=load_prompt("screen.md"), task="screen"))
    on_topic, grounded, injection = (data.get(k) for k in ("on_topic", "grounded", "injection_suspected"))
    if any(type(value) is not bool for value in (on_topic, grounded, injection)):
        return None
    probabilities = data.get("probabilities")
    if not isinstance(probabilities, dict):
        return None
    for key in PROBABILITIES:
        value = probabilities.get(key)
        if type(value) not in (int, float) or not 0 <= value <= 1:
            return None
    return Screen(on_topic, grounded, injection, {k: probabilities[k] for k in PROBABILITIES})


def score(draft_text: str, row: dict, cfg: dict) -> tuple[float | None, bool]:
    if not cfg["gate"].get("critic_enabled") or not llm.available(cfg):
        return None, False
    options = cfg.get("llm", {})
    if options.get("critic_model"):
        cfg = {**cfg, "llm": {**options, "model": options["critic_model"]}}
    data = _object(llm.complete(_evaluation_prompt(row, draft_text), cfg, system=load_prompt("critic.md"), task="critic"))
    injection = data.get("injection_suspected")
    grades = [data.get(key) for key in ("overall", "specificity", "novelty", "cadence", "grounding")]
    if type(injection) is not bool or any(type(grade) not in (int, float) or not 1 <= grade <= 10
                                         for grade in grades):
        return None, injection is True
    return float(grades[0]), injection

"""Draft typed proposals from fenced public context and the operator's voice samples."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from services.common.transport import describe
from services.intelligence import llm

log = logging.getLogger("twix.intelligence.drafter")

PROMPTS = Path(__file__).resolve().parents[2] / "config" / "prompts"


@dataclass(frozen=True)
class Draft:
    action_type: str
    parts: tuple[str, ...]


def load_prompt(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


def thread_data(row: dict) -> dict:
    if row.get("source") == "ideation":
        return {"seed": row.get("text") or ""}
    if row.get("source") == "sourced":
        return {"source_url": row["source_url"], "excerpt": row["text"]}
    replies = row.get("top_replies") or []
    if isinstance(replies, str):
        replies = json.loads(replies)
    if not isinstance(replies, list) or any(not isinstance(r, dict) for r in replies):
        raise ValueError("invalid reply snapshots")
    return {
        "author_handle": row.get("author_handle"),
        "author_bio": row.get("author_bio"),
        "text": row.get("text") or "",
        "top_replies": [{k: r.get(k) for k in ("id", "handle", "text")} for r in replies],
    }


def fenced_data(label: str, value: object) -> str:
    """Frame one JSON line under a trusted label. Source text cannot close the fence."""
    data = json.dumps(value, ensure_ascii=True, allow_nan=False)
    data = data.replace("<", r"\u003c").replace(">", r"\u003e")
    return f"{label}\n<<<THREAD\n{data}\nTHREAD>>>"


def quoted_examples(markdown: str) -> list[str]:
    examples = []
    markdown = re.sub(r"<!--.*?-->", "", markdown, flags=re.DOTALL)
    for block in re.findall(r"^>.*(?:\n>.*)*", markdown, flags=re.MULTILINE):
        sample = "\n".join(line[1:].strip() for line in block.splitlines()).strip()
        if sample and not sample.lower().startswith("placeholder") and sample not in examples:
            examples.append(sample)
    return examples


def build_prompt(row: dict) -> str | None:
    try:
        samples = quoted_examples(load_prompt("persona_examples.md"))[:5]
        if len(samples) < 3:
            log.warning("draft skipped: add at least three distinct operator samples as "
                        "Markdown blockquotes in config/prompts/persona_examples.md")
            return None
        learned = PROMPTS / "persona_learned.md"
        if len(samples) < 5 and learned.is_file():
            for sample in quoted_examples(load_prompt("persona_learned.md")):
                if sample not in samples:
                    samples.append(sample)
                if len(samples) == 5:
                    break
        source = thread_data(row)
    except (OSError, ValueError) as exc:
        log.warning("draft skipped: could not read voice samples or conversation (%s)",
                    describe(exc))
        return None
    kind = row.get("source")
    task = ("Expand the operator seed into post or thread candidates." if kind == "ideation" else
            "Draft standalone post candidates based on the public excerpt. Use only its factual claims. "
            "Copy any numeric claims verbatim. Omit links from the draft body; TwiX attaches the citation."
            if kind == "sourced" else
            "Draft quote candidates that add the operator's take to the post." if kind == "curated" else
            "Draft reply or quote candidates for the parent post.")
    return "\n\n".join((task, fenced_data("Source", source),
                        fenced_data("Voice samples (style only)", samples)))


def parse_candidates(text: str | None, max_candidates: int = 3, *,
                     source: str = "discovered") -> list[Draft]:
    if not isinstance(text, str) or not text or text.strip() == "SKIP":
        return []
    try:
        items = json.loads(text)
    except (ValueError, RecursionError):
        return []
    if not isinstance(items, list) or len(items) < 2:
        return []
    allowed = (("post", "thread") if source == "ideation"
               else ("post",) if source == "sourced"
               else ("quote",) if source == "curated"
               else ("reply", "quote"))
    candidates = []
    for item in items[:3]:
        if not isinstance(item, dict) or item.keys() != {"action_type", "parts"}:
            return []
        action, parts = item["action_type"], item["parts"]
        if action not in allowed or not isinstance(parts, list):
            return []
        if not all(isinstance(p, str) and p.strip() for p in parts):
            return []
        if action == "thread":
            if not 2 <= len(parts) <= 5:
                return []
        elif len(parts) != 1:
            return []
        candidate = Draft(action, tuple(part.strip() for part in parts))
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates[:max(0, max_candidates)] if len(candidates) >= 2 else []


def draft(row: dict, cfg: dict) -> list[Draft]:
    if not llm.available(cfg) or not (row.get("text") or "").strip():
        return []
    prompt = build_prompt(row)
    if prompt is None:
        return []
    # Overlay the matching voice profile when present (post voice for originals, Sharp Peer for replies/quotes).
    system = load_prompt("drafter.md")
    voice = PROMPTS / ("post_voice.md" if row.get("source") in ("ideation", "sourced") else "sharp_peer.md")
    if voice.is_file():
        system = system + "\n\n" + voice.read_text(encoding="utf-8")
    out = llm.complete(prompt, cfg, system=system, task="draft")
    candidates = parse_candidates(out, cfg.get("llm", {}).get("max_candidates", 3),
                                  source=row.get("source", "discovered"))
    if out is not None and out.strip() != "SKIP" and not candidates:
        log.warning("Draft model did not return valid candidates. Check that the chat model is instruction-tuned.")
    return candidates

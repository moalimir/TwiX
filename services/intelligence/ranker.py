"""Score estimated engagement with the pinned xAI value model's weighted terms."""
from __future__ import annotations

import logging
import re
from functools import cache
from pathlib import Path

log = logging.getLogger("twix.intelligence.ranker")
_PARAMS = Path(__file__).resolve().parents[2] / "vendor/x-algorithm/home-mixer/params/param.rs"
HEADS = ("favorite", "reply", "retweet", "profile_click", "not_interested",
         "block_author", "mute_author", "report")
_PARAM = re.compile(
    r'param!\(\s*\w+,\s*f64,\s*"rust_home_mixer_(\w+)_weight",\s*(-?\d+(?:\.\d+)?)\s*\);'
)


@cache
def _weights() -> dict[str, float]:
    defaults = dict(_PARAM.findall(_PARAMS.read_text(encoding="utf-8")))
    return {head: float(defaults[head]) for head in HEADS}


def score_draft(predictions: dict[str, float] | None) -> float | None:
    """Return the pre-offset weighted sum, or None when comparable inputs are unavailable."""
    if not isinstance(predictions, dict):
        return None
    for head in HEADS:
        p = predictions.get(head)
        if type(p) not in (int, float) or not 0 <= p <= 1:
            return None
    try:
        weights = _weights()
    except (OSError, KeyError, ValueError) as exc:
        log.warning("Ranker defaults unavailable: %s", exc)
        return None
    return sum(predictions[head] * weights[head] for head in HEADS)

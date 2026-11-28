"""Text similarity for dedup and relevance.

shortcut: lexical Jaccard stands in for cosine-over-embeddings until a real
embedding provider (sentence-transformers / local model) is wired; upgrade when
`gate.cosine_similarity_max` needs semantic (not lexical) matching.
"""
from __future__ import annotations

import re

_WORD = re.compile(r"[a-z0-9']+")


def tokens(text: str) -> set[str]:
    return set(_WORD.findall((text or "").lower()))


def jaccard(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    return inter / len(ta | tb)


def max_similarity(text: str, others: list[str]) -> float:
    """Highest Jaccard of `text` against any string in `others` (0.0 if none)."""
    return max((jaccard(text, o) for o in others), default=0.0)

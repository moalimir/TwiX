"""Text similarity for dedup and relevance."""
from __future__ import annotations

import logging
import math
import re

from services.intelligence.llm import local_url

log = logging.getLogger("twix.intelligence.similarity")

_WORD = re.compile(r"[a-z0-9']+")


def tokens(text: str) -> set[str]:
    return set(_WORD.findall((text or "").lower()))


def jaccard(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    return inter / len(ta | tb)


def _vector_scale(vector: list[float]) -> float:
    if not isinstance(vector, list) or not vector:
        raise ValueError("invalid embedding dimensions")
    try:
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in vector):
            raise ValueError("invalid embedding values")
    except OverflowError as exc:
        raise ValueError("invalid embedding values") from exc
    scale = max(map(abs, vector))
    if scale == 0:
        raise ValueError("zero embedding")
    return scale


def embed(texts: list[str], cfg: dict) -> list[list[float]] | None:
    """Embed a batch with local Ollama and return None if any vector is unavailable."""
    if not texts:
        return []
    try:
        import httpx

        response = httpx.post(
            f"{local_url()}/api/embed",
            json={"model": cfg.get("llm", {}).get("embedding_model", "nomic-embed-text"),
                  "input": texts, "truncate": False},
            timeout=120,
            trust_env=False,
        )
        response.raise_for_status()
        vectors = response.json()["embeddings"]
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise ValueError("invalid embedding count")
        size = len(vectors[0])
        for vector in vectors:
            _vector_scale(vector)
            if len(vector) != size:
                raise ValueError("inconsistent embedding dimensions")
        return vectors
    except Exception:  # dependency, network, or response failure
        log.warning("Local Ollama embeddings unavailable")
        return None


def _unit_vector(vector: list[float]) -> list[float]:
    scale = _vector_scale(vector)
    scaled = [value / scale for value in vector]
    length = math.hypot(*scaled)
    return [value / length for value in scaled]


def max_similarity(vector: list[float], others: list[list[float]]) -> float:
    """Return the highest cosine similarity, or 0.0 for an empty comparison set."""
    if not others:
        return 0.0
    direction = _unit_vector(vector)
    best = -1.0
    for other in others:
        candidate = _unit_vector(other)
        if len(candidate) != len(direction):
            raise ValueError("inconsistent embedding dimensions")
        similarity = 1.0 if vector == other else math.fsum(a * b for a, b in zip(direction, candidate))
        best = max(best, similarity)
    return min(1.0, best)

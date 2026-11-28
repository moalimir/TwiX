"""Offline tests for local embeddings and cosine similarity."""
from __future__ import annotations

import math
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.intelligence import similarity


def test_embed_batches_text_locally() -> None:
    texts = ["draft", "parent", "reply"]
    vectors = [[1, 2], [2, 1], [1, -1]]
    response = Mock()
    response.json.return_value = {"embeddings": vectors}
    post = Mock(return_value=response)
    with patch.dict(sys.modules, {"httpx": SimpleNamespace(post=post)}), patch.dict(os.environ):
        os.environ.pop("OLLAMA_HOST", None)
        os.environ["OPENROUTER_API_KEY"] = "unused"
        assert similarity.embed([], {}) == []
        post.assert_not_called()
        assert similarity.embed(texts, {"llm": {"provider": "openrouter"}}) == vectors
        post.assert_called_once_with(
            "http://localhost:11434/api/embed",
            json={"model": "nomic-embed-text", "input": texts, "truncate": False},
            timeout=120, trust_env=False,
        )
        post.reset_mock()
        os.environ["OLLAMA_HOST"] = "http://127.0.0.1:11435/"
        assert similarity.embed(texts, {"llm": {"embedding_model": "custom"}}) == vectors
        post.assert_called_once_with(
            "http://127.0.0.1:11435/api/embed",
            json={"model": "custom", "input": texts, "truncate": False},
            timeout=120, trust_env=False,
        )
        response.raise_for_status.assert_called()


def test_embed_fails_closed_and_redacts_errors() -> None:
    response = Mock()
    post = Mock(return_value=response)
    texts = ["draft", "parent"]
    malformed_vectors = (
        None, [[1, 0]], [[1], [1, 2]], [[], []], [[1], [0]], [[1], ["2"]],
        [[1], [True]], [[1], [float("nan")]], [[1], [float("inf")]], [[1], [10**500]],
    )
    with (patch.dict(sys.modules, {"httpx": SimpleNamespace(post=post)}),
          patch.dict(os.environ, {"OLLAMA_HOST": "http://localhost:11434"}),
          patch.object(similarity.log, "warning") as warning):
        for malformed in malformed_vectors:
            response.json.return_value = {"embeddings": malformed}
            assert similarity.embed(texts, {}) is None
        response.json.side_effect = ValueError("private response body")
        assert similarity.embed(texts, {}) is None
        response.raise_for_status.side_effect = RuntimeError("private HTTP details")
        assert similarity.embed(texts, {}) is None
        post.side_effect = RuntimeError("private transport details")
        assert similarity.embed(texts, {}) is None
        assert warning.call_count == len(malformed_vectors) + 3
        assert all(call.args == ("Local Ollama embeddings unavailable",) and not call.kwargs
                   for call in warning.call_args_list)

        post.reset_mock()
        os.environ["OLLAMA_HOST"] = "https://openrouter.ai"
        assert similarity.embed(texts, {}) is None
        post.assert_not_called()


def test_cosine_handles_angles_and_vector_magnitudes() -> None:
    assert similarity.max_similarity([1, 0], []) == 0.0
    assert similarity.max_similarity([3, 4], [[3, 4]]) == 1.0
    assert similarity.max_similarity([2, 0], [[-1, 0]]) == -1.0
    assert similarity.max_similarity([2, 0], [[-1, 0], [0, 4]]) == 0.0
    assert math.isclose(similarity.max_similarity([1, 0], [[8, 6], [3, 4]]), 0.8)
    assert math.isclose(similarity.max_similarity([1.5e308, 1.5e308], [[5e-324, 5e-324]]), 1.0)
    for invalid in ([], [0, 0], [1], [1, float("nan")], [1, float("inf")], [1, "2"], [0, True]):
        try:
            similarity.max_similarity([1, 0], [[1, 0], invalid])
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid embedding accepted: {invalid}")


if __name__ == "__main__":
    test_embed_batches_text_locally()
    test_embed_fails_closed_and_redacts_errors()
    test_cosine_handles_angles_and_vector_magnitudes()
    print("all similarity tests passed")

"""Offline checks for the OpenAI-compatible gateway provider. No network."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.intelligence import llm

GATEWAY_CFG = {"llm": {"provider": "gateway", "gateway_url": "http://localhost:9000/v1",
                       "hosted_public_prompts": True, "model": "gemini-flash"}}


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeHttpx:
    def __init__(self, payload=None, error=None):
        self.payload, self.error, self.calls = payload, error, []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return FakeResponse(self.payload)


class GatewayTests(unittest.TestCase):
    def install(self, fake):
        real = sys.modules.get("httpx")
        sys.modules["httpx"] = fake
        self.addCleanup(lambda: sys.modules.__setitem__("httpx", real) if real
                        else sys.modules.pop("httpx", None))
        return fake

    def test_resolve_requires_url_and_opt_in(self):
        self.assertEqual(llm.resolve_provider(GATEWAY_CFG), "gateway")
        self.assertIsNone(llm.resolve_provider(
            {"llm": {**GATEWAY_CFG["llm"], "hosted_public_prompts": False}}))
        self.assertIsNone(llm.resolve_provider(
            {"llm": {**GATEWAY_CFG["llm"], "gateway_url": None}}))
        self.assertEqual(llm.resolve_provider({"llm": {"provider": "auto"}}), "ollama")

    def test_complete_posts_to_chat_completions_without_key(self):
        fake = self.install(FakeHttpx(payload={"choices": [{"message": {"content": "answer"}}]}))
        with patch.dict(os.environ, {}, clear=True):
            out = llm.complete("p", GATEWAY_CFG, system="s")
        self.assertEqual(out, "answer")
        url, kwargs = fake.calls[0]
        self.assertEqual(url, "http://localhost:9000/v1/chat/completions")
        self.assertEqual(kwargs["headers"], {})
        self.assertEqual([m["role"] for m in kwargs["json"]["messages"]], ["system", "user"])
        self.assertEqual(kwargs["json"]["model"], "gemini-flash")

    def test_complete_sends_bearer_when_key_present(self):
        fake = self.install(FakeHttpx(payload={"choices": [{"message": {"content": "x"}}]}))
        with patch.dict(os.environ, {"LLM_GATEWAY_API_KEY": "secret"}):
            llm.complete("p", GATEWAY_CFG)
        self.assertEqual(fake.calls[0][1]["headers"], {"Authorization": "Bearer secret"})

    def test_health_lists_missing_task_models(self):
        from services.operator import health

        cfg = {"llm": {**GATEWAY_CFG["llm"], "critic_model": "quality",
                       "gateway_tasks": {"response": {"model": "judgment"}}}}
        def models(url, headers):
            return {"data": [{"id": GATEWAY_CFG["llm"]["model"]}]}

        with patch.dict(os.environ, {"LLM_GATEWAY_API_KEY": "test"}):
            result = health._chat_probe(cfg, get=models)
        self.assertFalse(result["ok"])
        self.assertEqual(result["detail"], "Missing models: judgment, quality")

    def test_gateway_tasks_pick_model_and_effort(self):
        cfg = {"llm": {**GATEWAY_CFG["llm"], "gateway_tasks": {
            "draft": {"effort": "high"}, "response": {"model": "terra", "effort": "medium"},
            "screen": {"effort": "extreme"}}}}
        fake = self.install(FakeHttpx(payload={"choices": [{"message": {"content": "x"}}]}))
        for task in ("draft", "response", "screen", None):
            llm.complete("p", cfg, task=task)
        bodies = [call[1]["json"] for call in fake.calls]
        self.assertEqual((bodies[0]["model"], bodies[0]["reasoning_effort"]), ("gemini-flash", "high"))
        self.assertEqual((bodies[1]["model"], bodies[1]["reasoning_effort"]), ("terra", "medium"))
        self.assertNotIn("reasoning_effort", bodies[2])  # unknown effort values are never sent
        self.assertNotIn("reasoning_effort", bodies[3])
        # Ollama keeps its own model: gateway task overrides never leak into a local call.
        local = {"llm": {"provider": "ollama", "model": "llama3.1", "gateway_tasks": cfg["llm"]["gateway_tasks"]}}
        self.assertEqual(llm.task_options(local, "response")["model"], "llama3.1")

    def test_complete_returns_none_on_error(self):
        self.install(FakeHttpx(error=RuntimeError("boom")))
        self.assertIsNone(llm.complete("p", GATEWAY_CFG))

    def test_seed_config_routes_to_local_ollama(self):
        seed = llm.local_seed_config(GATEWAY_CFG)
        self.assertEqual(seed["llm"]["provider"], "ollama")

    def test_null_seed_model_keeps_hosted_provider(self):
        cfg = {"llm": {**GATEWAY_CFG["llm"], "local_ideation_model": None}}
        self.assertEqual(llm.local_seed_config(cfg)["llm"]["provider"], "gateway")


if __name__ == "__main__":
    unittest.main()

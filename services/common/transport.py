"""Recognize transport failures without storing raw provider messages."""
from __future__ import annotations

import re


def failure_reason(error: Exception | str) -> str | None:
    if type(error).__name__ == "NoBurner":  # before the text checks: its message may quote a sign-in error
        return "burner_unavailable"
    status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
    text = str(error).lower().replace("_", " ").replace("-", " ")
    if "cloudflare" in text or "challenge" in text:
        return "challenge"
    if status == 429 or re.search(r"\b429\b|rate limit", text):
        return "http_429"
    if status == 403 or re.search(r"\b403\b", text):
        return "http_403"
    if status == 401 or re.search(r"\b(?:401|cookies?|auth|authentication|login|unauthorized)\b", text):
        return "expired_cookie"
    return None

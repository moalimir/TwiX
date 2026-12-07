"""Recognize transport failures without storing raw provider messages."""
from __future__ import annotations

import re
import traceback
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[2])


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


def describe(error: BaseException) -> str:
    """The error's type and where TwiX code raised it, innermost first; never its message, which can
    hold tokens, cookies or scraped text."""
    frames = [f for f in traceback.extract_tb(error.__traceback__)
              if f.filename.startswith(_ROOT) and "site-packages" not in f.filename]
    where = " < ".join(f"{Path(f.filename).name}:{f.lineno}" for f in reversed(frames[-3:]))
    return f"{type(error).__name__} at {where}" if where else type(error).__name__

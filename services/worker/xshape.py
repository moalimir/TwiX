"""Reshape posts from X's new web app (rolled out from November 2026) into the classic form twscrape parses.

The new app keeps the GraphQL envelope (instructions, entries, tweet_results, user_results) and
twscrape already reads its users. Posts moved their text and date into `details`, their counters
into `counts`, the reply link into `reply_to_results`, the entities into top-level lists, and the
quote link into `quoted_tweet_results`. `classic` copies them back to the classic places in place.
Classic posts pass through unchanged, so one parser serves both apps.
"""
from __future__ import annotations

import email.utils
from datetime import datetime, timezone

COUNTS = ("reply_count", "retweet_count", "favorite_count", "quote_count", "bookmark_count")


def classic(doc):
    """Walk a response and rewrite every new-app post in it; returns the same object."""
    if isinstance(doc, list):
        for item in doc:
            classic(item)
    elif isinstance(doc, dict):
        if isinstance(doc.get("binding_values"), list):  # a link card
            doc["binding_values"] = [b for b in doc["binding_values"] if _typed(b)]
        if doc.get("__typename") == "Tweet":
            author = _author(doc)
            if author and isinstance(doc.get("details"), dict):
                _post(doc)
            legacy = doc.get("legacy")
            if "legacy" in doc and "full_text" not in (legacy or {}):  # a stub, often a quote in a quote:
                doc["__typename"] = "TweetStub"  # hide it from twscrape, which would fail and dump to /tmp
            elif author and isinstance(legacy, dict):  # authors often arrive with a partial profile:
                legacy.setdefault("user_id_str", author["rest_id"])  # twscrape then stands in a placeholder
        for value in doc.values():
            classic(value)
    return doc


def _typed(binding) -> bool:
    """New-app card values drop their `type` (`{"string_value": ...}`); twscrape needs it. Empty
    values (images X withheld) are dropped."""
    value = binding.get("value") if isinstance(binding, dict) else None
    if not isinstance(value, dict):
        return False
    if "type" not in value:
        kind = next((key[:-len("_value")] for key in value if key.endswith("_value")), None)
        if kind is None:
            return False
        value["type"] = kind.upper()  # string_value -> STRING, image_value -> IMAGE, user_value -> USER
    return True


def _author(doc: dict) -> dict | None:
    """The post's author when it has an ID; twscrape stands in a placeholder if the profile is partial."""
    user = ((doc.get("core") or {}).get("user_results") or {}).get("result")
    return user if isinstance(user, dict) and user.get("rest_id") else None


def _full(doc: dict) -> bool:
    """A post with its text and author, not a stub holding little more than IDs."""
    has_text = isinstance(doc.get("details"), dict) or "full_text" in (doc.get("legacy") or {})
    return bool(_author(doc)) and has_text


def _post(doc: dict) -> None:
    details, counts = doc["details"], doc.get("counts") or {}
    legacy = doc["legacy"] = dict(doc.get("legacy") or {})
    legacy.setdefault("full_text", details.get("full_text", ""))
    if details.get("display_text_range"):
        legacy.setdefault("display_text_range", details["display_text_range"])
    if isinstance(details.get("created_at_ms"), int):
        when = datetime.fromtimestamp(details["created_at_ms"] / 1000, timezone.utc)
        legacy.setdefault("created_at", email.utils.format_datetime(when))
    for key in COUNTS:
        legacy.setdefault(key, counts.get(key, 0))
    if reply := (doc.get("reply_to_results") or {}).get("rest_id"):
        legacy.setdefault("in_reply_to_status_id_str", reply)
    to_user = doc.get("reply_to_user_results") or {}
    if to_user.get("rest_id"):
        legacy.setdefault("in_reply_to_user_id_str", to_user["rest_id"])
        screen_name = ((to_user.get("result") or {}).get("core") or {}).get("screen_name")
        if screen_name:
            legacy.setdefault("in_reply_to_screen_name", screen_name)
    entities = legacy["entities"] = dict(legacy.get("entities") or {})
    entities.setdefault("hashtags", details.get("hashtag_entities") or [])
    entities.setdefault("symbols", details.get("cashtag_entities") or [])
    entities.setdefault("urls", doc.get("url_entities") or [])
    entities.setdefault("user_mentions", [{"name": "", **m} for m in doc.get("mention_entities") or []])
    if quoted := (doc.get("quoted_tweet_results") or {}).get("result"):
        legacy.setdefault("is_quote_status", True)
        if quoted.get("rest_id"):
            legacy.setdefault("quoted_status_id_str", quoted["rest_id"])
        if _full(quoted):  # else twscrape would drop this post with its quote
            doc.setdefault("quoted_status_result", {"result": quoted})

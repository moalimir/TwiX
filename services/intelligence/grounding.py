"""Verify numeric claims and attach the operator-supplied public citation."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_TOKEN = re.compile(r"(?<!\w)[+−-]?\w+(?:[.,:/+–-]\w+)*[%‰+]?")
# shortcut: common benchmark units only, extend when calibration finds a recurring unit.
_MEASUREMENT = re.compile(
    r"(?<![\w.])[+−-]?\d+(?:[.,]\d+)*[ \t]*"
    r"(?:(?:ns|[µμu]s|ms|s|sec|fps|tok/s|tokens/s|req/s|requests/s|"
    r"KB|MB|GB|TB|KiB|MiB|GiB|TiB|Hz|kHz|MHz|GHz|W|°C|°F)\b|[%‰])"
)


def valid_source(url: str, excerpt: str) -> bool:
    if not 0 < len(url) <= 200 or not 0 < len(excerpt.strip()) <= 3500:
        return False
    if any(not 32 < ord(char) < 127 or char in '<>\\' for char in url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and bool(parsed.hostname) and "." in parsed.hostname
                and parsed.username is None and parsed.port in (None, 443))
    except ValueError:
        return False


def _numeric_tokens(text: str) -> set[str]:
    return ({token for token in _TOKEN.findall(text) if any(char.isnumeric() for char in token)}
            | set(_MEASUREMENT.findall(text)))


def cited_post(text: str, url: str, excerpt: str) -> str | None:
    footer = "\n\n" + url
    body = text.strip().removesuffix(footer).strip()
    if not body or url in body or len(body + footer) > 280:
        return None
    if not _numeric_tokens(body) <= _numeric_tokens(re.sub(r"https?://\S+", "", excerpt)):
        return None
    return body + footer

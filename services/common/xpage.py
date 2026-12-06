"""X web page hooks shared by the write adapter and the discovery reader."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

SPEC = json.loads((Path(__file__).resolve().parents[2] / "extension" / "twix-session" / "x_actions.json").read_text())
SEL = SPEC["selectors"]


def challenged(url: str) -> bool:
    path = urlsplit(url).path.rstrip("/")
    return any(path == p or path.startswith(p + "/") for p in SPEC["challenge_paths"])

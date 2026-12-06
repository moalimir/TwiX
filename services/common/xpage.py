"""X web page hooks shared by the write adapter and the discovery reader."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
SPEC = json.loads((ROOT / "extension" / "twix-session" / "x_actions.json").read_text())
PRIMARY_STATUS = ROOT / "data" / "primary-status.json"  # the primary's last check, by the write adapter
SEL = SPEC["selectors"]


def challenged(url: str) -> bool:
    path = urlsplit(url).path.rstrip("/")
    return any(path == p or path.startswith(p + "/") for p in SPEC["challenge_paths"])


# Read-only canary for the write hooks: run on a page of posts (home), it names each write control
# that matches on no post, or returns None when no post is shown yet. Primary and burner checks run it.
CANARY = [[name, [SEL[key] for key in keys]] for name, keys in
          (("like", ("like", "liked")), ("bookmark", ("bookmark", "bookmarked")), ("repost", ("retweet",)))]
CANARY_JS = """(groups) => { const posts = [...document.querySelectorAll('article')];
  if (!posts.length) return null;
  return groups.filter(([, sels]) => !posts.some((p) => sels.some((s) => p.querySelector(s)))).map(([name]) => name); }"""


def app_name(classic: bool) -> str:
    return "classic layout" if classic else "new web app"


def hooks_note(missing: list | None) -> str:
    if missing is None:
        return "not checked (no post shown)"
    return "ok" if not missing else "missing: " + ", ".join(missing)

"""Offline checks for the pinned xAI weighted score and the critic fallback."""
from __future__ import annotations

import hashlib
import math
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.intelligence import ranker


def test_pinned_source():
    hashes = {
        "LICENSE": "c71d239df91726fc519c6eb72d318ec65820627232b2f796219e87dcf35d0ab4",
        "home-mixer/params/param.rs": "cbe14f864d1b5ebb310c6c49246c9787680b0b513404b851ff424ffedf9a1c90",
        "xai-value-model/scoring.rs": "d9c48738e33c3c4ffceef35275724c552992d2b0f1683a78fc4c0c508c2fdb7f",
    }
    for path, expected in hashes.items():
        assert hashlib.sha256((ROOT / "vendor/x-algorithm" / path).read_bytes()).hexdigest() == expected


def test_weighted_score():
    p = dict(favorite=.2, reply=.03, retweet=.01, profile_click=.05, not_interested=.001,
             block_author=.0001, mute_author=.0002, report=.00001)
    # 0.708*.2 + 5*.03 + .01 + 0*.05 - 53.07*.001 - 31.2*.0001 - 58.8*.0002 - 234*.00001
    assert math.isclose(ranker.score_draft(p), .23131)
    assert ranker.score_draft({**p, "report": .01}) < 0
    assert ranker.score_draft(dict.fromkeys(ranker.HEADS, 0)) == 0
    for invalid in [True, "0.1", float("nan"), float("inf"), -0.01, 1.01]:
        assert ranker.score_draft({**p, "reply": invalid}) is None
    assert ranker.score_draft({"favorite": 1.0}) is None
    assert ranker.score_draft(None) is None
    ranker._weights.cache_clear()
    with patch.object(ranker, "_PARAMS", ROOT / "absent-fixture"):
        assert ranker.score_draft(p) is None
    assert math.isclose(ranker.score_draft(p), .23131)


if __name__ == "__main__":
    test_pinned_source()
    test_weighted_score()
    print("ranker tests passed")

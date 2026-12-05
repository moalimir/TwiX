#!/usr/bin/env python3
"""Preview a difficult reply without opening the queue."""
from __future__ import annotations

import argparse
import sys
import warnings
from getpass import GetPassWarning, getpass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.common.config import settings
from services.intelligence import response


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public", action="store_true", help="Allow the configured provider for public excerpts.")
    args = parser.parse_args(argv)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            goal = getpass("Goal: ").strip()
            excerpt = getpass("Selected excerpt (one line): ").strip()
    except (GetPassWarning, EOFError, KeyboardInterrupt):
        print("Input needs a terminal with hidden entry.", file=sys.stderr)
        return 2
    if not goal or not excerpt or len(goal) > response.MAX_GOAL or len(excerpt) > response.MAX_EXCERPT:
        print("Provide a goal up to 500 characters and an excerpt up to 3500 characters.", file=sys.stderr)
        return 2

    cfg = settings()
    cfg = response.private_config(cfg, args.public or cfg.get("llm", {}).get("private_replies_hosted") is True)
    result = response.draft(goal, {"parent": excerpt}, cfg)
    if result is None:
        print("No valid response received.", file=sys.stderr)
        return 1
    print(result.decision.capitalize())
    if result.text:
        print(result.text)
    print(result.rationale)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

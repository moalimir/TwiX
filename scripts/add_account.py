#!/usr/bin/env python3
"""Add a twscrape burner to data/accounts.db from browser cookies (read-only pool).

Usage:
    python scripts/add_account.py --prompt
    python scripts/add_account.py <username> "auth_token=xxx; ct0=yyy"

Or set TWIX_BURNER_USER and TWIX_BURNER_COOKIES in the shell environment and run with no args.
Cookies are exported from a logged-in burner's browser session; never a primary account.
"""
from __future__ import annotations

import asyncio
import os
import sys
from getpass import getpass
from pathlib import Path

ACCOUNTS_DB = Path(__file__).resolve().parents[1] / "data" / "accounts.db"


async def add(username: str, cookies: str) -> None:
    from twscrape import API  # imported here so --help works without the dep

    api = API(str(ACCOUNTS_DB))
    await api.pool.add_account_cookies(username, cookies)
    print(f"added burner {username!r} to {ACCOUNTS_DB}")


def main() -> None:
    if sys.argv[1:] == ["--prompt"]:
        if not sys.stdin.isatty():
            sys.exit("Run --prompt in an interactive Terminal.")
        username = input("Discovery account username: ").strip().lstrip("@")
        auth_token = getpass("auth_token value: ").strip()
        ct0 = getpass("ct0 value: ").strip()
        if not auth_token or not ct0:
            sys.exit("Both cookie values are required.")
        cookies = f"auth_token={auth_token}; ct0={ct0}"
    elif len(sys.argv) == 3:
        username, cookies = sys.argv[1], sys.argv[2]
    else:
        username = os.environ.get("TWIX_BURNER_USER", "")
        cookies = os.environ.get("TWIX_BURNER_COOKIES", "")
    if not username or not cookies:
        sys.exit('usage: add_account.py --prompt or <username> "auth_token=xxx; ct0=yyy" '
                 "(or set TWIX_BURNER_USER / TWIX_BURNER_COOKIES)")
    os.umask(0o077)
    if ACCOUNTS_DB.is_file():
        ACCOUNTS_DB.chmod(0o600)
    asyncio.run(add(username, cookies))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Always-on browser for the TwiX browser write path.

Keeps one browser running on the primary profile with remote debugging on 127.0.0.1, so the
adapter attaches per action (execution.browser.cdp_url) instead of starting a browser each time.
About every execution.browser.keepalive_minutes (jittered) it runs the adapter's read-only
`check`, which loads x.com/home, verifies the signed-in handle, and runs the write-hook canary. That
refresh keeps the session cookies current; a check that says pause (exit 4) trips the breaker, as a
refused write would. The service never sends anything. It exits non-zero when the browser goes away,
so launchd or systemd restarts it.

The pydoll engine starts the installed Google Chrome directly, with no
automation flags. cloakbrowser starts through its wrapper, which adds its own stealth arguments
and license handling.
"""
from __future__ import annotations

import logging
import os
import random
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_adapter  # noqa: E402
from browser_adapter import Stop  # noqa: E402

log = logging.getLogger("twix.browser")
CHROME = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "google-chrome-stable", "google-chrome")
OFFSCREEN = "--window-position=-2400,-2400"


def chrome_path() -> str | None:
    for candidate in CHROME:
        found = candidate if os.path.isabs(candidate) and os.path.exists(candidate) else shutil.which(candidate)
        if found:
            return found
    return None


def debug_args(port: int) -> list[str]:
    return [f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1"]


def chrome_args(profile: Path, port: int, offscreen: bool) -> list[str]:
    args = [f"--user-data-dir={profile}", *debug_args(port), "--no-first-run", "--no-default-browser-check"]
    return [*args, *([OFFSCREEN] if offscreen else []), "https://x.com/home"]


def next_wait(minutes: float, uniform=random.uniform) -> float:
    return max(5.0, minutes) * 60 * uniform(0.8, 1.2)


def alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5) as response:
            return response.status == 200
    except OSError:
        return False


def check() -> tuple[int, str]:
    """Refresh the session through the adapter's own identity check; it never writes."""
    try:
        result = subprocess.run([sys.executable, str(Path(browser_adapter.__file__)), "check"],
                                capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        return 1, "check timed out"
    return result.returncode, (result.stdout or result.stderr).strip()[-300:]


def pause_twix(detail: str, db_path: Path | None = None) -> None:
    """Fail closed on what the check saw (signed out, challenge, wrong account, missing hooks)."""
    from services.common.db import DB_PATH, connect
    from services.common.transport import failure_reason
    from services.operator.scheduler import trip

    with closing(connect(db_path or DB_PATH)) as con, con:
        trip(con, failure_reason(detail) or "write_refused")


def stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(15)
        except subprocess.TimeoutExpired:
            process.kill()


def serve(cfg: dict) -> int:
    engine, cdp_url = browser_adapter.browser_options(cfg)
    if not cdp_url:
        log.error("set execution.browser.cdp_url, for example http://127.0.0.1:9222")
        return 2
    port = urlsplit(cdp_url).port
    if alive(port):
        log.error("port %s already answers; another browser is using it", port)
        return 2
    profile = browser_adapter.profile_dir(cfg)
    browser_adapter.pin_browser(profile, engine)
    options = cfg.get("execution", {}).get("browser") or {}
    offscreen = options.get("offscreen") is not False
    minutes = float(options.get("keepalive_minutes") or 20)
    with ExitStack() as stack:
        process = None
        if engine == "cloakbrowser":
            from cloakbrowser import launch_persistent_context

            context = launch_persistent_context(
                str(profile), headless=False, args=[*debug_args(port), *([OFFSCREEN] if offscreen else [])])
            stack.callback(context.close)
        else:
            executable = chrome_path()
            if executable is None:
                log.error("Google Chrome not found")
                return 2
            process = subprocess.Popen([executable, *chrome_args(profile, port, offscreen)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            stack.callback(stop, process)

        def running() -> bool:
            return (process is None or process.poll() is None) and alive(port)

        for _ in range(60):
            if alive(port):
                break
            time.sleep(1)
        else:
            log.error("the browser did not open its debugging port")
            return 1
        log.info("%s running on %s with profile %s", engine, cdp_url, profile)
        while True:
            deadline = time.monotonic() + next_wait(minutes)
            while time.monotonic() < deadline:
                time.sleep(30)
                if not running():
                    log.error("the browser exited")
                    return 1
            code, detail = check()
            if code == 0:
                log.info("session refreshed: %s", detail)
            else:
                log.warning("session check failed (exit %s): %s", code, detail)
                if code == browser_adapter.PAUSE:
                    pause_twix(detail)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pydoll").setLevel(logging.WARNING)  # per-call CDP chatter
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # run cleanup so Chrome is not orphaned
    _, cfg = browser_adapter.settings()
    try:
        return serve(cfg)
    except Stop as exc:
        log.error("%s", exc)
        return exc.code


if __name__ == "__main__":
    sys.exit(main())

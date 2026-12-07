#!/usr/bin/env python3
"""TwiX live-write adapter: drives a TwiX-only browser profile with the configured engine.

Usage: browser_adapter.py <action> <target_tweet_id> <target_user_id> <content> [media...]
       browser_adapter.py login | check

Prints one JSON object on success: {"tweet_id": "..."} for post/reply/quote, {"ok": true}
otherwise (login adds "username"; check also adds "app" and "write_hooks", and pauses when a
write hook matches no post on home). Exit 3: nothing sent, try later (profile busy, Chrome
missing, target not shown). Exit 4: nothing sent, pause TwiX (signed out, challenge, wrong
account, page changed). Any other failure: the outcome is unknown and TwiX asks for
reconciliation.

`execution.browser.engine` picks how the browser is driven; every engine runs the same steps:
  pydoll       (default) Pydoll drives the installed Google Chrome over raw CDP through its
               Playwright-compatible API; clicks follow human-like curved mouse paths.
  cloakbrowser CloakBrowser's patched Chromium through its Playwright wrapper, for servers. The
               operator installs it and keeps their own license key; TwiX never reads the key.
A profile keeps the browser it was first used with (Chrome or CloakBrowser): a switch would show X
a new device on the same account, so the adapter pauses instead.

By default the browser opens for one action and closes after it. With execution.browser.cdp_url
set (loopback only), the adapter attaches to the always-on browser run by
scripts/browser_service.py, opens one tab, and closes only that tab.

Each write is confirmed by X's own response to it (CreateTweet, FavoriteTweet, a bookmark, or a
friendship change), on X's classic layout and its new web app alike; the page state is the fallback.

Stealth: a visible window, no viewport, user agent, or header overrides, and clicks and typing as
real input events with human-paced pauses. The page reports itself visible and focused even when the
window is off screen or behind other apps (focus emulation). The profile (execution.browser.profile_dir) belongs to
the primary account only; the adapter checks the signed-in handle against
discovery.primary_handle before every action.
"""
from __future__ import annotations

import fcntl
import json
import os
import random
import re
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from services.common.xpage import (CANARY, CANARY_JS, PRIMARY_STATUS, SEL, SPEC, app_name,  # noqa: E402
                                   challenged, hooks_note)

LOCK = ROOT / "data" / "browser.lock"
WRITES = ("post", "reply", "quote")
TWEET_TARGET = ("reply", "quote", "like", "bookmark")
USER_TARGET = ("follow", "unfollow")
NUMERIC = re.compile(r"^[1-9][0-9]{0,19}$")
NOT_SENT, PAUSE = 3, 4
PAGE_MS = 45_000
BROWSER_MARK = ".twix-browser"  # which browser built this profile: chrome or cloakbrowser


class Stop(Exception):
    """Nothing was sent; `code` tells TwiX whether to retry later or pause."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# ---- pure helpers -----------------------------------------------------------

def parse_args(argv: list[str]) -> dict:
    action, tweet_id, user_id, content, *media = [*argv, "", "", "", ""][:4] + argv[4:]
    if action in ("login", "check"):
        return {"action": action, "media": []}
    if action not in WRITES + TWEET_TARGET + USER_TARGET:
        raise ValueError(f"unsupported action {action[:20]!r}")
    if action in TWEET_TARGET and not NUMERIC.match(tweet_id):
        raise ValueError(f"{action} needs a numeric tweet ID")
    if action in USER_TARGET and not NUMERIC.match(user_id):
        raise ValueError(f"{action} needs a numeric user ID")
    if action in WRITES and not content.strip():
        raise ValueError(f"{action} needs text")
    if media and action not in WRITES:
        raise ValueError(f"{action} cannot carry media")
    if any(not Path(m).is_file() for m in media):
        raise ValueError("a media file is missing")
    return {"action": action, "tweet_id": tweet_id, "user_id": user_id, "content": content, "media": media}


def url_for(job: dict) -> str:
    action, urls = job["action"], SPEC["urls"]
    if action in ("post", "reply"):
        return urls[action].format(tweet_id=job.get("tweet_id"), text=quote(job["content"], safe=""))
    if action in USER_TARGET:
        return urls["user"].format(user_id=job["user_id"])
    if action in TWEET_TARGET:
        return urls["status"].format(tweet_id=job["tweet_id"])
    return urls["home"]  # signed out, home shows X's sign-in form; signed in, the account hook at once


def created_id(payload) -> str | None:
    """The new post ID from X's CreateTweet (or long-post) response."""
    for key in ("create_tweet", "notetweet_create"):
        try:
            value = str(payload["data"][key]["tweet_results"]["result"]["rest_id"])
        except (KeyError, TypeError):
            continue
        return value if NUMERIC.match(value) else None
    return None


def write_response(kind: str):
    """Matches X's response to a write; the new app's cross-origin preflight (OPTIONS) is skipped."""
    pattern = re.compile(SPEC["writes"][kind])
    return lambda response: response.request.method == "POST" and bool(pattern.search(response.url))


class Unconfirmed(Exception):
    """X answered the click without a clear yes or no; the scheduler marks the send for reconcile."""


def require_accepted(response, kind: str) -> None:
    """After the click, a 4xx or an error body is X refusing: nothing was made. A 5xx can come after X
    already took the write, so it is an unknown outcome, never "not sent" (that would retry it)."""
    if accepted(response):
        return
    if response.status < 500:
        raise Stop(PAUSE, f"X refused the {kind} (HTTP {response.status})")
    raise Unconfirmed(f"X answered the {kind} with HTTP {response.status}: check X, then reconcile")


def accepted(response) -> bool:
    """X took the write: a 2xx status and, for GraphQL, no errors in the body."""
    try:
        body = response.json()
    except Exception:
        body = None
    return 200 <= response.status < 300 and not (isinstance(body, dict) and body.get("errors"))


def status_id(href: str | None) -> str | None:
    match = re.search(r"/status/(\d{1,20})", href or "")
    return match[1] if match else None


def pause(low: float = 0.7, high: float = 2.2) -> None:
    time.sleep(random.uniform(low, high))


# ---- browser steps ------------------------------------------------------------

STEP_MS = 30_000  # Pydoll fails any single browser call after 60 s, so long waits poll in steps


def signed_in_handle(page, wait_ms: int = 15_000) -> str | None:
    account = page.locator(SEL["account"]).first
    deadline = time.monotonic() + wait_ms / 1000
    while True:
        left = int((deadline - time.monotonic()) * 1000)
        try:
            account.wait_for(state="visible", timeout=max(1, min(left, STEP_MS)))
            break
        except Exception:
            if left <= STEP_MS:
                return None
            time.sleep(1)  # the sign-in flow reloads the page, and a wait on a reloading page fails fast
    match = re.search(r"@(\w{1,15})", account.inner_text())
    link = page.locator(SEL["profile_link"]).first
    if not match and link.count():  # a narrow window collapses the sidebar and hides the handle text
        match = re.fullmatch(r"/(\w{1,15})", link.get_attribute("href") or "")
    return match[1] if match else None


def guard(page, expected: str | None) -> str:
    """Refuse to act on a challenge, a signed-out profile, or another account."""
    if challenged(page.url) or page.locator(SEL["challenge"]).count():
        raise Stop(PAUSE, "challenge shown by X")
    handle = signed_in_handle(page)
    if challenged(page.url):
        raise Stop(PAUSE, "challenge shown by X")
    if handle is None:
        raise Stop(PAUSE, "login required: the TwiX browser profile is signed out")
    if expected and handle.lower() != expected.lower():
        raise Stop(PAUSE, f"wrong account: signed in as @{handle}, not @{expected}")
    return handle


def visible(locator, wait_ms: int = 15_000) -> bool:
    try:
        locator.wait_for(state="visible", timeout=wait_ms)
        return True
    except Exception:
        return False


def settled_box(locator, tries: int = 20) -> dict:
    """The control's box once two reads 0.25 s apart agree: a post's media loads and pushes it."""
    box = locator.bounding_box()
    for _ in range(tries):
        time.sleep(0.25)
        again = locator.bounding_box()
        if box and again and all(abs(box[k] - again[k]) < 1 for k in box):
            if again["width"] <= 0 or again["height"] <= 0:
                break
            return again
        box = again
    raise Stop(NOT_SENT, "the control kept moving or has no size; nothing clicked")


def click(page, locator) -> None:
    """Pydoll moves the pointer along a human-like curve and presses only if the control is still the
    element under it; otherwise nothing is clicked. CloakBrowser pages click directly (Playwright waits
    for a stable, unobscured target itself)."""
    mouse = getattr(getattr(page, "tab", None), "mouse", None)  # only Pydoll pages expose a native tab
    if mouse is None:
        locator.click()
        return
    locator.scroll_into_view_if_needed()
    box = settled_box(locator)
    x = box["x"] + box["width"] * random.uniform(0.35, 0.65)
    y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
    mouse.move(x, y, humanize=True)
    if not locator.evaluate("(e, [x, y]) => e.contains(document.elementFromPoint(x, y))", [x, y]):
        raise Stop(NOT_SENT, "the control moved or is covered; nothing clicked")
    pause(0.05, 0.2)
    mouse.down()
    pause(0.04, 0.12)
    mouse.up()


def human_type(page, text: str) -> None:
    for word in re.findall(r"\S+\s*|\s+", text):
        page.keyboard.type(word, delay=random.uniform(35, 120))
        if random.random() < 0.15:
            pause(0.2, 0.7)


def text_of(locator) -> str:
    return locator.evaluate("e => e.value ?? e.innerText") or ""  # the new app's composer is a textarea


def toggle(page, kind: str, button, done) -> dict:
    """Click a like, bookmark, or follow control; X's response to it is the confirmation."""
    try:
        with page.expect_response(write_response(kind), timeout=15_000) as response:
            click(page, button)
            confirm = page.locator(SEL["confirm"]).first
            if kind == "unfollow" and visible(confirm, 5_000):
                pause(0.4, 1.0)
                click(page, confirm)
    except Stop:
        raise
    except Exception:  # no response seen: fall back to the page state
        return {"ok": True} if visible(done, 5_000) else {"error": f"{kind} not confirmed"}
    require_accepted(response.value, kind)
    return {"ok": True}


def send(page, job: dict) -> str | None:
    """Click send and return the new post ID from X's response, else from the sent toast."""
    button = page.locator(SEL["send"]).first
    for _ in range(60):  # media uploads keep the button disabled
        if button.get_attribute("aria-disabled") != "true" and button.get_attribute("disabled") is None:
            break
        time.sleep(1)
    pause()
    with page.expect_response(write_response("post"), timeout=30_000) as response:
        click(page, button)
    require_accepted(response.value, "post")
    try:
        tweet_id = created_id(response.value.json())
    except Exception:
        tweet_id = None
    if tweet_id is None:
        link = page.locator(SEL["sent_link"]).first
        tweet_id = status_id(link.get_attribute("href")) if visible(link, 8_000) else None
    return tweet_id


def open_page(page, job: dict) -> None:
    try:
        page.goto(url_for(job), wait_until="domcontentloaded", timeout=PAGE_MS)
    except Exception as exc:
        raise Stop(NOT_SENT, f"x.com did not load ({type(exc).__name__})") from None


def act(page, job: dict, expected: str | None) -> dict:
    action = job["action"]
    open_page(page, job)
    handle = guard(page, expected)
    if action == "check":
        return check_hooks(page, handle)
    pause(1.2, 3.0)
    if action in USER_TARGET:
        # /i/user/{id} redirects to the handle; the new app's follow control is labelled with it
        match = re.fullmatch(r"/(\w{1,15})", urlsplit(page.url).path)
        hooks = {"user_id": job["user_id"], "handle": match[1] if match else ""}
        follow = page.locator(SEL["follow"].format(**hooks)).first
        following = page.locator(SEL["following"].format(**hooks)).first
        if not visible(page.locator(f"{SEL['follow']}, {SEL['following']}".format(**hooks)).first):
            raise Stop(NOT_SENT, "profile not shown (suspended, blocked, or page changed)")
        if action == "follow":
            return {"ok": True} if following.count() else toggle(page, "follow", follow, following)
        return {"ok": True} if follow.count() else toggle(page, "unfollow", following, follow)
    if action in ("post", "reply"):
        composer = page.locator(SEL["composer"]).first
        if not visible(composer) or not text_of(composer).strip():
            raise Stop(PAUSE, "composer did not open with the text (page changed)")
        if job["media"]:
            page.locator(SEL["file_input"]).first.set_input_files(job["media"])
        tweet_id = send(page, job)
        return {"tweet_id": tweet_id} if tweet_id else {"error": "post sent but no ID seen"}
    tweet = page.locator(SEL["tweet"].format(tweet_id=job["tweet_id"])).first
    if not visible(tweet):
        raise Stop(NOT_SENT, "post not shown (deleted, protected, or page changed)")
    if action == "quote":
        click(page, tweet.locator(SEL["retweet"]).first)
        option = page.locator(SEL["quote"]).first
        if not visible(option, 5_000):
            page.keyboard.press("Escape")
            raise Stop(PAUSE, "quote option not found (page changed)")
        pause(0.4, 1.0)
        click(page, option)
        composer = page.locator(SEL["composer"]).first
        if not visible(composer):
            raise Stop(PAUSE, "quote composer did not open (page changed)")
        click(page, composer)
        human_type(page, job["content"])
        if job["media"]:
            page.locator(SEL["file_input"]).first.set_input_files(job["media"])
        tweet_id = send(page, job)
        return {"tweet_id": tweet_id} if tweet_id else {"error": "quote sent but no ID seen"}
    on, done = (SEL["like"], SEL["liked"]) if action == "like" else (SEL["bookmark"], SEL["bookmarked"])
    if tweet.locator(done).count():
        return {"ok": True}
    button = tweet.locator(on).first
    if not button.count():
        raise Stop(PAUSE, f"{action} button not found (page changed)")
    return toggle(page, action, button, tweet.locator(done).first)


def check_hooks(page, handle: str) -> dict:
    """Which X app the primary gets, and whether the write hooks still match its posts; read-only."""
    app = app_name(bool(page.locator(SEL["classic_layout"]).count()))
    visible(page.locator("article").first)
    missing = page.evaluate(CANARY_JS, CANARY)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    PRIMARY_STATUS.write_text(json.dumps({"handle": handle, "app": app, "write_hooks": hooks_note(missing), "at": stamp}))
    if missing:
        raise Stop(PAUSE, f"write hooks not found on X's {app} ({', '.join(missing)}): X changed its page")
    return {"ok": True, "username": handle, "app": app, "write_hooks": hooks_note(missing)}


def settings() -> tuple[str | None, dict]:
    from services.common.config import settings as load

    cfg = load()
    handle = (cfg.get("discovery", {}).get("primary_handle") or "").lstrip("@") or None
    return handle, cfg


def profile_dir(cfg: dict) -> Path:
    profile = Path((cfg.get("execution", {}).get("browser") or {}).get("profile_dir") or "data/browser-profile")
    return profile if profile.is_absolute() else ROOT / profile


def browser_options(cfg: dict) -> tuple[str, str | None]:
    """(engine, cdp_url) from settings; a bad value pauses TwiX before anything starts."""
    from services.common.config import browser_cdp_url, browser_engine

    engine = browser_engine(cfg)
    if engine is None:
        raise Stop(PAUSE, "unsupported execution.browser.engine")
    try:
        return engine, browser_cdp_url(cfg)
    except ValueError as exc:
        raise Stop(PAUSE, str(exc)) from None


def pin_browser(profile: Path, engine: str) -> None:
    """One browser per profile: installed Chrome (pydoll) or CloakBrowser, never both."""
    browser = "cloakbrowser" if engine == "cloakbrowser" else "chrome"
    mark = profile / BROWSER_MARK
    if not mark.is_file():
        profile.mkdir(parents=True, exist_ok=True)
        mark.write_text(browser + "\n")
        return
    used = mark.read_text().strip()
    if used != browser:
        raise Stop(PAUSE, f"this profile was set up with {used}; set a new execution.browser.profile_dir "
                          f"and sign in again to use {browser}")


def keep_open(context, pages: list) -> None:
    """Stop Pydoll from closing tabs TwiX did not open when it disconnects from the always-on browser.

    shortcut: Pydoll 3.0.1 closes every tab it adopted on disconnect (Playwright leaves them open), and
    has no public switch, so this drops them from its private page list. Recheck on each Pydoll upgrade;
    if the attribute is gone this raises before any action, so nothing is sent.
    """
    adopted = {id(page._impl) for page in pages}
    impl = context._impl
    impl._pages = [page for page in impl._pages if id(page) not in adopted]


def start_page(stack: ExitStack, engine: str, profile: Path, args: list[str], cdp_url: str | None):
    if engine == "cloakbrowser" and not cdp_url:
        from cloakbrowser import launch_persistent_context

        context = launch_persistent_context(str(profile), headless=False, humanize=True, args=args)
        stack.callback(context.close)
        return context.pages[0] if context.pages else context.new_page()
    if engine == "pydoll":
        from pydoll.playwright.sync_api import sync_playwright
    else:  # attach to the always-on CloakBrowser with the plain Playwright it installs
        from playwright.sync_api import sync_playwright
    playwright = stack.enter_context(sync_playwright())
    if cdp_url:
        context = playwright.chromium.connect_over_cdp(cdp_url).contexts[0]
        existing = list(context.pages)
        page = context.new_page()
        if engine == "pydoll":
            keep_open(context, existing)
        stack.callback(page.close)
        return focus(page, engine)
    context = playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile), channel="chrome", headless=False, no_viewport=True, args=args)
    stack.callback(context.close)
    return focus(context.pages[0] if context.pages else context.new_page(), engine)


def focus(page, engine: str):
    """A window behind other apps reports itself hidden and unfocused, and Chrome then stalls input.
    Focus emulation keeps the page visible and focused without taking the desktop's focus.
    Playwright (the CloakBrowser engines) already enables it on every page; Pydoll does not."""
    if engine == "pydoll":
        page.tab.execute_command({"method": "Emulation.setFocusEmulationEnabled", "params": {"enabled": True}})
    return page


@contextmanager
def browser_page(cfg: dict, *, show: bool):
    engine, cdp_url = browser_options(cfg)
    profile = profile_dir(cfg)
    pin_browser(profile, engine)
    offscreen = (cfg.get("execution", {}).get("browser") or {}).get("offscreen") is not False
    args = ["--window-position=-2400,-2400"] if offscreen and not show and not cdp_url else []
    with ExitStack() as stack:
        try:
            page = start_page(stack, engine, profile, args, cdp_url)
        except ImportError:
            raise Stop(NOT_SENT, f"{engine} not installed: see requirements.txt and requirements-engines.txt") from None
        except Exception as exc:
            if type(exc).__name__ == "CloakBrowserLicenseError":
                raise Stop(PAUSE, "CloakBrowser license check failed: run python -m cloakbrowser login") from None
            where = "the always-on browser did not answer" if cdp_url else "the browser did not start"
            raise Stop(NOT_SENT, f"{where} ({type(exc).__name__})") from None
        try:
            yield page
        finally:
            pause(0.5, 1.5)


def run(job: dict) -> dict:
    expected, cfg = settings()
    if job["action"] != "login" and expected is None:
        raise Stop(PAUSE, "set discovery.primary_handle before using the browser write path")
    if job["action"] not in ("login", "check"):
        from services.common.db import connect
        from services.operator.executor import CLAIM_ENV, claim_problem

        with closing(connect()) as con:
            problem = claim_problem(con, cfg, job["action"], job.get("tweet_id"), job.get("user_id"),
                                    os.environ.get(CLAIM_ENV))
        if problem:
            raise Stop(NOT_SENT, problem)
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop(NOT_SENT, "the TwiX browser profile is busy") from None
        with browser_page(cfg, show=job["action"] == "login") as page:
            if job["action"] == "login":
                open_page(page, job)
                print("Waiting for you to sign in by hand in the Chrome window that just opened "  # stderr: stdout is JSON
                      "(up to 10 minutes). This ends by itself; pressing Stop loses the sign-in.", file=sys.stderr, flush=True)
                handle = signed_in_handle(page, wait_ms=600_000)  # the operator signs in by hand
                if handle is None:
                    raise Stop(PAUSE, "login required: no sign-in within 10 minutes")
                if expected and handle.lower() != expected.lower():
                    raise Stop(PAUSE, f"wrong account: signed in as @{handle}, not @{expected}")
                return {"ok": True, "username": handle}
            return act(page, job, expected)


def main(argv: list[str]) -> int:
    try:
        job = parse_args(argv)
        result = run(job)
    except ValueError as exc:
        print(f"browser_adapter: bad input: {exc}", file=sys.stderr)
        return PAUSE
    except Stop as exc:
        print(f"browser_adapter: {exc}", file=sys.stderr)
        return exc.code
    except Exception as exc:  # after a click the outcome is unknown
        print(f"browser_adapter: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return 1
    if result.get("error"):
        print(f"browser_adapter: {result['error']}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

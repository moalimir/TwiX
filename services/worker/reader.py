"""Discovery reads through a burner's own Chrome profile, driven by Pydoll.

The reader opens the X page a person would open (a List, a search, a post, a profile), keeps
the GraphQL JSON that page loads itself, and parses it with twscrape's parsers, so ingest and
the auditor get the same Tweet and User objects. There is no cookie-only HTTP client: X began
suspending those in November 2026.

Each worker cycle or audit pass opens one burner's browser and closes it at the end, so no
memory is held between polls. Burners rotate, least recently used first. Each profile has its
own lock, and the reader refuses a profile signed in as anything but its own burner, and stops
everything if it finds the primary account there.

    python -m services.worker.reader login [handle]   # sign in a burner in a visible window
    python -m services.worker.reader check            # confirm each burner is still signed in
"""
from __future__ import annotations

import argparse
import base64
import asyncio
import fcntl
import json
import logging
import random
import re
import sys
import time
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from services.common.config import ROOT, settings
from services.common.xpage import CANARY, CANARY_JS, SEL, SPEC, app_name, challenged, hooks_note
from services.worker.xshape import classic

log = logging.getLogger("twix.worker.reader")

PROFILES = ROOT / "data" / "burner-profiles"
LOCK_FILE, USED_FILE, STATUS_FILE = ".twix-lock", ".twix-used", ".twix-status"
# the classic layout calls x.com/i/api/graphql; X's newer layout calls api.x.com/graphql
GRAPHQL = re.compile(r"https://(?:x\.com/i/api|api\.x\.com)/graphql/[^/?]+/(\w+)")
HANDLE = re.compile(r"^\w{1,15}$")
LOGIN_PATHS = ("/i/flow/login", "/login")
X = "https://x.com"
PAGE_MS = 45_000
CAPTURES = ROOT / "data" / "captures"
API = re.compile(r"https://(?:x\.com/i/api|api\.x\.com)/")
WAITS = (15.0, 8.0)  # seconds to wait for X's data after a page load, then after each scroll
MAX_SCROLLS = 40  # shortcut: about 800 items per read at X's page size; raise only if audits need more
BUSY_WAIT = 600.0
OFFSCREEN = ["--window-position=-2400,-2400"]


class ReadError(RuntimeError):
    """X refused a read. The text and status_code map to a breaker reason in failure_reason."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class XUnreachable(ReadError):
    """x.com did not load at all, e.g. Wi-Fi not up yet after sleep. Nothing reached X, so the
    cycle is skipped without a breaker trip; Health shows discovery going stale if it persists."""


class NoBurner(RuntimeError):
    """No usable burner profile (none signed in, possibly suspended, or holding the primary)."""


class BurnersBusy(RuntimeError):
    """Every burner profile is in use by another reader; try again next cycle."""


def _models():
    from twscrape import models  # parsers only; twscrape's HTTP client is never used
    return models


async def _human_pause(low: float, high: float) -> None:
    await asyncio.sleep(random.uniform(low, high))


STEP_MS = 30_000  # Pydoll fails any single browser call after 60 s, so long waits poll in steps


async def signed_in_handle(page, wait_ms: int = 15_000) -> str | None:
    account = page.locator(SEL["account"]).first
    deadline = time.monotonic() + wait_ms / 1000
    while True:
        left = int((deadline - time.monotonic()) * 1000)
        try:
            step = max(1, min(left, STEP_MS))
            # a wait started before a full page load can hang past its own timeout
            await asyncio.wait_for(account.wait_for(state="visible", timeout=step), step / 1000 + 5)
            break
        except Exception:
            if left <= STEP_MS:
                return None
            await asyncio.sleep(1)  # the sign-in flow reloads the page, and a wait on a reloading page fails fast
    match = re.search(r"@(\w{1,15})", await account.inner_text())
    link = page.locator(SEL["profile_link"]).first
    if not match and await link.count():  # a narrow window collapses the sidebar and hides the handle text
        match = re.fullmatch(r"/(\w{1,15})", await link.get_attribute("href") or "")
    return match[1] if match else None


class BrowserReader:
    """The twscrape.API read methods that ingest and the auditor call, over one open X page."""

    def __init__(self, page, *, pause=_human_pause, waits=WAITS):
        self.page, self._pause, self._waits = page, pause, waits
        self._names: dict[str, str] = {}  # user ID -> handle, from everything parsed so far
        self._authors: dict[str, str] = {}  # post ID -> author handle, for the new app's post routes
        self.newer = False  # X's new web app (set by verify), which needs in-app navigation

    # ---- the twscrape-shaped API ----

    async def list_timeline(self, list_id: int, limit: int = -1):
        for tweet in await self._collect(f"{X}/i/lists/{int(list_id)}", ("ListLatestTweetsTimeline", "ListTimeline"),
                                         lambda doc: _models().parse_tweets(doc), limit):
            yield tweet

    async def search(self, q: str, limit: int = -1):
        for tweet in await self._collect(f"{X}/search?q={quote(q)}&src=typed_query&f=live", ("SearchTimeline", "SearchByRawQuery"),
                                         lambda doc: _models().parse_tweets(doc), limit):
            yield tweet

    async def user_by_login(self, login: str):
        if not HANDLE.match(login):
            return None
        users = await self._collect(f"{X}/{login}", ("UserByScreenName",), _one_user, 1)
        return users[0] if users else None

    async def tweet_details(self, twid: int):
        tweets = await self._collect(await self._post_url(int(twid)), ("TweetDetail",),
                                     lambda doc: [t for t in [_models().parse_tweet(doc, int(twid))] if t], 1)
        return tweets[0] if tweets else None

    async def tweet_replies(self, twid: int, limit: int = -1):
        parent = int(twid)
        for tweet in await self._collect(
                await self._post_url(parent), ("TweetDetail",),
                lambda doc: _models().parse_tweets(doc, accept=lambda t: t.inReplyToTweetId == parent), limit):
            yield tweet

    async def user_tweets(self, uid: int, limit: int = -1):
        for tweet in await self._collect(f"{X}/i/user/{int(uid)}", ("UserTweets", "UserOriginalsTimeline"),
                                         lambda doc: _models().parse_tweets(doc), limit):
            yield tweet

    async def followers(self, uid: int, limit: int = -1):
        for user in await self._people(uid, "followers", ("Followers", "followersQuery"), limit):
            yield user

    async def following(self, uid: int, limit: int = -1):
        for user in await self._people(uid, "following", ("Following", "followingQuery"), limit):
            yield user

    # ---- page steps ----

    async def verify(self, expected: str, primary: str) -> str:
        """The signed-in handle, refused unless it is this burner and never the primary."""
        try:
            await self.page.goto(f"{X}/home", wait_until="domcontentloaded", timeout=PAGE_MS)
        except Exception as exc:  # a stalled load is this burner's problem: record it, do not crash the check
            raise XUnreachable(f"x.com did not load for burner profile {expected} ({type(exc).__name__})") from None
        await self.check_page()
        handle = await signed_in_handle(self.page)
        await self.check_page()
        if handle is None:
            raise ReadError(f"login required: burner profile {expected} is signed out")
        if primary and handle.lower() == primary:
            raise NoBurner(f"burner profile {expected} is signed in as the primary @{handle}: "
                           "sign it out (identity isolation)")
        if handle.lower() != expected.lower():
            raise ReadError(f"wrong account: burner profile {expected} is signed in as @{handle}")
        self.newer = not await self.page.locator(SEL["classic_layout"]).count()
        return handle

    async def write_hooks(self) -> list | None:
        """The write-hook canary on this page of posts: read-only, as burners never write. It warns
        early when X changes the controls the primary will need."""
        try:
            await asyncio.wait_for(self.page.locator("article").first.wait_for(state="visible", timeout=15_000), 20)
        except Exception:
            return None
        return await self.page.evaluate(CANARY_JS, CANARY)

    async def check_page(self) -> None:
        path = urlsplit(self.page.url).path.rstrip("/")
        if path in LOGIN_PATHS or any(path.startswith(p + "/") for p in LOGIN_PATHS):
            raise ReadError("login required: the burner profile is signed out")
        if challenged(self.page.url) or await self.page.locator(SEL["challenge"]).count():
            raise ReadError("challenge shown by X to a discovery burner")

    async def _people(self, uid: int, tab: str, ops: tuple[str, ...], limit: int) -> list:
        handle = self._names.get(str(uid))
        if handle is None:
            users = await self._collect(f"{X}/i/user/{int(uid)}", ("UserByRestId", "UserByScreenName"),
                                        _one_user, 1)
            handle = users[0].username if users else None
        if not handle:
            return []
        return await self._collect(f"{X}/{handle}/{tab}", ops, lambda doc: _models().parse_users(doc), limit)

    async def _post_url(self, twid: int) -> str:
        """The new app routes a post in-app only under its author's handle (/i/status loads no thread);
        for a post not seen yet, a load of /i/status redirects to that path."""
        handle = self._authors.get(str(twid))
        if not self.newer:
            return f"{X}/i/status/{twid}"
        if handle is None:
            await self._pause(2.0, 6.0)
            await self.page.goto(f"{X}/i/status/{twid}", wait_until="domcontentloaded", timeout=PAGE_MS)
            await self.check_page()
            match = re.fullmatch(r"/(\w{1,15})/status/\d+", urlsplit(self.page.url).path)
            if not match:
                raise ReadError(f"post {twid} did not open (deleted, protected, or X changed the page)")
            handle = self._authors[str(twid)] = match[1]
            # that load showed the post as HTML only: start a fresh document so the in-app visit fetches
            await self.page.goto(f"{X}/home", wait_until="domcontentloaded", timeout=PAGE_MS)
        return f"{X}/{handle}/status/{twid}"

    async def _open(self, url: str) -> None:
        """Classic app: load the page. New app: navigate inside it as a link click would, because a
        fresh load renders the first page of posts into HTML and fetches only later pages as JSON."""
        if self.newer:
            await self.page.evaluate("(path) => { history.pushState({}, '', path);"
                                     " dispatchEvent(new PopStateEvent('popstate', {state: {}})); }",
                                     url.removeprefix(X))
        else:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=PAGE_MS)

    async def _collect(self, url: str, ops: tuple[str, ...], parse, limit: int) -> list:
        """Open `url`, parse each `ops` response it fetches, and scroll until `limit` items arrive."""
        got, items, ids = [], [], set()

        def keep(response) -> None:
            match = GRAPHQL.match(response.url)
            if match and match[1] in ops:
                got.append(response)

        self.page.on("response", keep)
        try:
            await self._pause(2.0, 6.0)
            await self._open(url)
            await self.check_page()
            if self.newer and not await self._arrived(lambda: bool(got), self._waits[0]):
                # the app answered from its cache: a fresh document fetches again
                await self.page.goto(f"{X}/home", wait_until="domcontentloaded", timeout=PAGE_MS)
                await self._pause(1.0, 2.5)
                await self._open(url)
                await self.check_page()
            used = scrolls = 0
            while await self._arrived(lambda: len(got) > used, self._waits[0 if used == 0 else 1]):
                while used < len(got):
                    response, used = got[used], used + 1
                    for item in parse(await self._json(response)):
                        if item.id not in ids:
                            ids.add(item.id)
                            items.append(item)
                            self._remember(item)
                if 0 <= limit <= len(items) or scrolls >= MAX_SCROLLS:
                    break
                scrolls += 1
                await asyncio.wait_for(self.page.mouse.wheel(0, random.randint(700, 1400)), 10)
                await self._pause(1.5, 3.5)
            await self.check_page()
            if not got:
                raise ReadError(f"{ops[0]} did not load (X changed the page or refused the read)")
        finally:
            self.page.remove_listener("response", keep)
        return items if limit < 0 else items[:limit]

    async def _json(self, response) -> dict:
        status = response.status
        if status == 429:
            raise ReadError("rate limit (429) on a discovery read", 429)
        if status in (401, 403):
            raise ReadError(f"X refused a discovery read ({status})", status)
        if status == 404:  # how X answers a suspended account's reads (twscrape issue #384)
            raise NoBurner("X answered 404 to a discovery read: the burner may be suspended")
        if status != 200:
            return {}
        try:
            body = await response.json()
        except Exception:
            return {}
        return classic(body) if isinstance(body, dict) else {}

    async def _arrived(self, ready, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while not ready():
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.25)
        return True

    def _remember(self, item) -> None:
        user = item if hasattr(item, "followersCount") else getattr(item, "user", None)
        if user is not None and getattr(user, "username", None):
            self._names[user.id_str] = user.username
            if user is not item:
                self._authors[str(item.id)] = user.username


def _one_user(doc: dict) -> list:
    user = _models().parse_user(doc)
    return [user] if user else []


# ---- burner profiles -----------------------------------------------------------

def burners(profiles: Path = PROFILES) -> list[str]:
    """Burner handles with a profile, least recently used first."""
    if not profiles.is_dir():
        return []
    names = [d.name for d in profiles.iterdir() if d.is_dir() and HANDLE.match(d.name)]
    return sorted(names, key=lambda name: _mtime(profiles / name / USED_FILE))


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def read_status(profile: Path) -> dict:
    try:
        return json.loads((profile / STATUS_FILE).read_text())
    except (OSError, ValueError):
        return {}


def _set_status(profile: Path, status: str, **extra: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (profile / STATUS_FILE).write_text(json.dumps({"status": status[:160], "at": stamp, **extra}))


def _lock(stack: AsyncExitStack, profile: Path) -> bool:
    handle = stack.enter_context((profile / LOCK_FILE).open("a"))  # closing it releases the lock
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


async def _launch(stack: AsyncExitStack, profile: Path, *, show: bool):
    from pydoll.playwright.async_api import async_playwright
    playwright = await stack.enter_async_context(async_playwright())
    context = await playwright.chromium.launch_persistent_context(
        user_data_dir=str(profile), channel="chrome", headless=False, no_viewport=True,
        args=[] if show else OFFSCREEN)  # X refuses headless Chrome
    stack.push_async_callback(context.close)
    page = context.pages[0] if context.pages else await context.new_page()
    # A window behind other apps reports itself hidden and unfocused, and Chrome then stalls wheel
    # input. Focus emulation keeps the page visible and focused without taking the desktop's focus.
    await page.tab.execute_command({"method": "Emulation.setFocusEmulationEnabled", "params": {"enabled": True}})
    return page


def _primary(cfg: dict) -> str:
    return (cfg.get("discovery", {}).get("primary_handle") or "").lstrip("@").lower()


@asynccontextmanager
async def open_reader(cfg: dict, *, profiles: Path = PROFILES, launch=_launch, busy_wait: float = BUSY_WAIT,
                      reader=BrowserReader):
    """Open the least recently used free burner for one cycle; its browser closes on exit.

    A signed-out or mismatched profile is skipped. A challenge, the primary in a burner profile,
    or no usable burner raises, so the caller's breaker fails closed.
    """
    primary, deadline, last = _primary(cfg), time.monotonic() + busy_wait, None
    while True:
        names = burners(profiles)
        if not names:
            raise NoBurner("no discovery burner: run python -m services.worker.reader login")
        busy, unreachable = 0, True
        for name in names:
            profile = profiles / name
            attempt = AsyncExitStack()
            try:
                if not _lock(attempt, profile):
                    busy += 1
                    await attempt.aclose()
                    continue
                current = reader(await launch(attempt, profile, show=False))
                await current.verify(name, primary)
            except (ReadError, NoBurner) as exc:
                await attempt.aclose()
                _set_status(profile, str(exc))
                if isinstance(exc, NoBurner) or "challenge" in str(exc):
                    raise
                log.warning("Skipping burner %s: %s", name, exc)
                last, unreachable = exc, unreachable and isinstance(exc, XUnreachable)
                continue
            except BaseException:
                await attempt.aclose()
                raise
            (profile / USED_FILE).touch()
            _set_status(profile, "ok", app=app_name(not current.newer))
            async with attempt:
                try:
                    yield current
                except (ReadError, NoBurner) as exc:
                    _set_status(profile, str(exc))
                    raise
            return
        if not busy:
            if unreachable:  # only page loads failed: offline, not a burner problem
                raise XUnreachable(f"x.com did not load for any discovery burner ({last})")
            raise NoBurner(f"no signed-in discovery burner ({last})")
        if time.monotonic() >= deadline:
            raise BurnersBusy("every discovery burner is busy")
        await asyncio.sleep(5)


# ---- operator commands -------------------------------------------------------

async def login(cfg: dict, handle: str | None = None, *, profiles: Path = PROFILES, launch=_launch) -> str:
    """Open a visible window for the operator to sign in a burner; name the profile after it."""
    wanted = (handle or "").lstrip("@").lower()
    if handle is not None and not HANDLE.match(wanted):
        raise SystemExit(f"not an X handle: {handle!r}")
    profile = profiles / (wanted or f".new-{int(time.time())}")
    profile.mkdir(parents=True, exist_ok=True)
    async with AsyncExitStack() as stack:
        if not _lock(stack, profile):
            raise SystemExit(f"burner profile {profile.name} is busy")
        page = await launch(stack, profile, show=True)
        await page.goto(SPEC["urls"]["home"], wait_until="domcontentloaded", timeout=PAGE_MS)  # see browser_adapter.url_for
        print("Waiting for you to sign in by hand in the Chrome window that just opened "
              "(up to 10 minutes). This ends by itself; pressing Stop loses the sign-in.", flush=True)
        got = await signed_in_handle(page, wait_ms=600_000)  # the operator signs in by hand
    if got is None:
        raise SystemExit(f"no sign-in within 10 minutes (profile kept at {profile})")
    if got.lower() == _primary(cfg):
        raise SystemExit(f"that is the primary account: sign it out of {profile} or delete that folder")
    if wanted and got.lower() != wanted:
        raise SystemExit(f"signed in as @{got}, not @{wanted}")
    if not wanted:
        target = profiles / got.lower()
        if target.exists():
            raise SystemExit(f"@{got} already has a profile: run login {got} instead (new one kept at {profile})")
        profile.rename(target)
        profile = target
    _set_status(profile, "ok")
    return got


async def check(cfg: dict, *, profiles: Path = PROFILES, launch=_launch) -> list[tuple[str, str]]:
    """(handle, status) for each burner profile; opens each one off screen in turn. A signed-in
    burner's status also records which X app it gets and the write-hook canary."""
    results = []
    for name in burners(profiles):
        profile = profiles / name
        try:
            async with AsyncExitStack() as stack:
                if not _lock(stack, profile):
                    results.append((name, "busy"))
                    continue
                current = BrowserReader(await launch(stack, profile, show=False))
                await current.verify(name, _primary(cfg))
                extra = {"app": app_name(not current.newer), "write_hooks": hooks_note(await current.write_hooks())}
            status = "ok"
        except (ReadError, NoBurner) as exc:
            status, extra = str(exc), {}
        _set_status(profile, status, **extra)
        results.append((name, status))
    return results


async def capture(cfg: dict, burner: str | None = None, handle: str = "X", *, profiles: Path = PROFILES,
                  out: Path = CAPTURES, launch=_launch, pause=_human_pause) -> Path:
    """Save the raw API responses X sends for each page discovery reads, to map X's new web app.
    Read-only, through one burner on either app. The files hold public posts: they stay local."""
    names = burners(profiles)
    name = (burner or (names[0] if names else "")).lstrip("@").lower()
    if name not in names:
        raise SystemExit(f"no burner profile {name or '(none)'}: run python -m services.worker.reader login")
    if not HANDLE.match(handle):
        raise SystemExit(f"not an X handle: {handle!r}")
    discovery = cfg.get("discovery", {})
    pages = [("search", f"{X}/search?q={quote(term)}&src=typed_query&f=live") for term in discovery.get("search_terms", [])[:1]]
    if discovery.get("list_id"):
        pages.append(("list", f"{X}/i/lists/{int(discovery['list_id'])}"))
    pages.append(("profile", f"{X}/{handle}"))
    folder = out / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    got = []

    def keep(response) -> None:
        if API.match(response.url) and getattr(getattr(response, "request", None), "method", "") != "OPTIONS":
            got.append(response)  # CORS preflights carry no body

    async with AsyncExitStack() as stack:
        if not _lock(stack, profiles / name):
            raise SystemExit(f"burner profile {name} is busy")
        page = await launch(stack, profiles / name, show=False)
        reader = BrowserReader(page, pause=pause)
        await reader.verify(name, _primary(cfg))
        page.on("response", keep)
        while pages:
            kind, url = pages.pop(0)
            got.clear()
            await pause(2.0, 5.0)
            await page.goto(url, wait_until="domcontentloaded", timeout=PAGE_MS)
            await reader.check_page()
            await pause(6.0, 9.0)
            (folder / kind).mkdir(mode=0o700, parents=True, exist_ok=True)
            # the new app renders the first page of posts into the HTML; scrolling fetches the rest as JSON
            (folder / kind / "page.html").write_text(await page.content())
            for _ in range(5):
                await asyncio.wait_for(page.mouse.wheel(0, random.randint(1200, 1800)), 10)
                await pause(2.5, 4.0)
            for n, response in enumerate(list(got)):
                record = {"url": response.url, "status": response.status}
                try:
                    record["body"] = await response.json()
                except Exception as exc:  # keep non-JSON bodies raw; a CORS preflight has none
                    try:
                        raw = await asyncio.wait_for(response.body(), 3)  # streaming endpoints never finish
                    except Exception:
                        continue
                    if not raw:
                        continue
                    record |= {"error": str(exc)[:200], "raw_base64": base64.b64encode(raw[:4_000_000]).decode()}
                op = urlsplit(response.url).path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".json")
                (folder / kind / f"{n:02d}-{op}.json").write_text(json.dumps(record, indent=1))
            if kind == "profile":  # then one of the account's posts, and its followers and following
                links = await page.evaluate("[...document.querySelectorAll('a[href*=\"/status/\"]')].map(a => a.getAttribute('href'))")
                post = next((u for u in links if re.fullmatch(rf"/{handle}/status/\d+", u, re.I)), None)
                pages += [("post", f"{X}{post}")] if post else []
                pages += [("followers", f"{X}/{handle}/followers"), ("following", f"{X}/{handle}/following")]
        page.remove_listener("response", keep)
    return folder


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.worker.reader")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="sign in a burner in a visible window").add_argument("handle", nargs="?")
    sub.add_parser("check", help="confirm each burner profile is still signed in")
    cap = sub.add_parser("capture", help="save the raw API responses of each page discovery reads (local only)")
    cap.add_argument("--burner", help="burner profile to use (default: the first)")
    cap.add_argument("--handle", default="X", help="public account whose profile, post and followers to open")
    args = ap.parse_args(argv)
    cfg = settings()
    if args.command == "capture":
        folder = asyncio.run(capture(cfg, args.burner, args.handle))
        files = sorted(folder.rglob("*.json"))
        for kind in sorted({f.parent.name for f in files}):
            ops = [f.stem.split("-", 1)[1] for f in files if f.parent.name == kind]
            print(f"{kind}: {len(ops)} responses ({', '.join(sorted(set(ops)))})")
        print(f"saved to {folder}")
        return 0
    if args.command == "login":
        print(f"burner @{asyncio.run(login(cfg, args.handle))} is ready")
        return 0
    results = asyncio.run(check(cfg))
    for name, status in results:
        seen = read_status(PROFILES / name) if status == "ok" else {}
        print(f"@{name}: {status}" + (f" ({seen['app']}; write hooks {seen['write_hooks']})" if "app" in seen else ""))
    if not results:
        print("no discovery burners: run python -m services.worker.reader login")
    return 0 if results and all(status == "ok" for _, status in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""Discovery reader: page reads, breaker mapping, burner rotation, and sign-in. Fake pages; no
browser, no X.

Run standalone:  python tests/test_reader.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.common.transport import failure_reason
from services.operator import health
from services.worker import main as worker_main, reader

GQL = "https://x.com/i/api/graphql/abc123/{}?variables=%7B%7D"


def _item(n: int, reply_to: int | None = None, handle: str = "alice"):
    user = SimpleNamespace(id_str="9", username=handle)
    return SimpleNamespace(id=n, id_str=str(n), user=user, inReplyToTweetId=reply_to)


class FakeModels:
    @staticmethod
    def parse_tweets(doc, accept=None):
        return [t for t in doc.get("items", []) if accept is None or accept(t)]

    parse_users = parse_tweets

    @staticmethod
    def parse_user(doc):
        return (doc.get("items") or [None])[0]

    @staticmethod
    def parse_tweet(doc, twid):
        return next((t for t in doc.get("items", []) if t.id == twid), None)


class Response:
    def __init__(self, op: str, items=(), status: int = 200):
        self.url, self.status, self.body = GQL.format(op), status, {"items": list(items)}

    async def json(self):
        return self.body


class Locator:
    def __init__(self, page, selector: str):
        self.page, self.selector = page, selector

    @property
    def first(self):
        return self

    async def wait_for(self, state, timeout):
        if not self.page.handle:
            raise TimeoutError

    async def inner_text(self):
        return f"Burner\n@{self.page.handle}"

    async def count(self):
        return int("iframe" in self.selector and self.page.captcha)


class Page:
    """`routes` maps a URL path to response batches: the first on load, one more per scroll."""

    def __init__(self, routes=None, handle: str | None = "alice", redirect: str | None = None):
        self.routes, self.handle, self.redirect, self.captcha = routes or {}, handle, redirect, False
        self.url, self.visits, self.listeners, self.batches = "about:blank", [], [], []
        self.mouse = SimpleNamespace(wheel=self._wheel)

    def on(self, event, listener):
        self.listeners.append(listener)

    def remove_listener(self, event, listener):
        self.listeners.remove(listener)

    def locator(self, selector):
        return Locator(self, selector)

    async def goto(self, url, **_):
        self.visits.append(url)
        self.url = self.redirect or url
        path = url.split("x.com", 1)[1].split("?")[0]
        self.batches = list(self.routes.get(path, []))
        self._emit()

    async def _wheel(self, dx, dy):
        self._emit()

    def _emit(self):
        if self.batches:
            for response in self.batches.pop(0):
                for listener in list(self.listeners):
                    listener(response)


async def _no_pause(*_):
    await asyncio.sleep(0)


def _reader(page):
    return reader.BrowserReader(page, pause=_no_pause, waits=(0.3, 0.3))


def _run(coro):
    with patch.object(reader, "_models", return_value=FakeModels):
        return asyncio.run(coro)


async def _all(gen):
    return [x async for x in gen]


def test_reads_scroll_filter_and_resolve_handles() -> None:
    page = Page({
        "/i/lists/7": [[Response("ListLatestTweetsTimeline", [_item(1), _item(2)]), Response("Other", [_item(99)])],
                       [Response("ListLatestTweetsTimeline", [_item(2), _item(3)])],
                       [Response("ListLatestTweetsTimeline", [_item(4)])]],
        "/i/status/5": [[Response("TweetDetail", [_item(5), _item(6, reply_to=5), _item(7, reply_to=6)])]],
        "/alice/followers": [[Response("Followers", [_item(11), _item(12)])]],
    })
    got = _run(_all(_reader(page).list_timeline(7, limit=3)))
    assert [t.id for t in got] == [1, 2, 3]  # other ops ignored, duplicates dropped, stopped at the limit
    assert len(page.listeners) == 0 and page.batches  # listener removed; did not scroll past the limit

    rd = _reader(page)
    assert [t.id for t in _run(_all(rd.tweet_replies(5, limit=5)))] == [6]  # direct replies only
    assert _run(rd.tweet_details(5)).id == 5
    # the author's handle came from the parsed tweets, so followers go straight to /alice/followers
    assert [u.id for u in _run(_all(rd.followers(9, limit=10)))] == [11, 12]
    assert page.visits[-1] == "https://x.com/alice/followers"
    assert _run(_reader(page).user_by_login("not a handle")) is None


def test_refusals_map_to_breakers() -> None:
    def fails(routes=None, **page_args):
        try:
            _run(_all(_reader(Page(routes, **page_args)).search("ai", limit=5)))
        except Exception as exc:
            return exc
        raise AssertionError("read did not fail")

    search = "/search"
    assert failure_reason(fails({search: [[Response("SearchTimeline", status=429)]]})) == "http_429"
    assert failure_reason(fails({search: [[Response("SearchTimeline", status=403)]]})) == "http_403"
    assert failure_reason(fails({search: [[Response("SearchTimeline", status=401)]]})) == "expired_cookie"
    suspended = fails({search: [[Response("SearchTimeline", status=404)]]})
    assert isinstance(suspended, reader.NoBurner) and failure_reason(suspended) == "burner_unavailable"
    assert failure_reason(fails(redirect="https://x.com/account/access")) == "challenge"
    assert failure_reason(fails(redirect="https://x.com/i/flow/login?redirect=1")) == "expired_cookie"
    changed = fails({})  # the page loaded none of the expected data
    assert isinstance(changed, reader.ReadError) and "did not load" in str(changed)
    page = Page({search: [[Response("SearchTimeline", [_item(1)])]]})
    page.captcha = True
    assert failure_reason(_run(_catch(_all(_reader(page).search("ai", limit=5))))) == "challenge"


async def _catch(coro):
    try:
        await coro
    except Exception as exc:
        return exc
    raise AssertionError("read did not fail")


def _profiles(root: Path, *names: str) -> Path:
    for name in names:
        (root / name).mkdir(parents=True)
    return root


def _launcher(handles: dict, opened: list):
    async def launch(stack, profile, *, show):
        opened.append((profile.name, show))
        stack.callback(lambda: opened.append((profile.name, "closed")))
        return Page(handle=handles.get(profile.name), redirect=handles.get("_redirect"))
    return launch


def test_open_reader_rotation_and_identity(tmp_path: Path) -> None:
    profiles = _profiles(tmp_path / "p", "alice", "bob", "carol", ".new-1")
    os.utime(_touch(profiles / "carol" / reader.USED_FILE), (1, 1))
    os.utime(_touch(profiles / "alice" / reader.USED_FILE), (2, 2))
    assert reader.burners(profiles) == ["bob", "carol", "alice"]  # never used first, then oldest use

    async def use(handles, cfg=None, where=profiles, **kwargs):
        opened = []
        async with reader.open_reader(cfg or {"discovery": {"primary_handle": "@me"}}, profiles=where,
                                      launch=_launcher(handles, opened), **kwargs) as rd:
            assert isinstance(rd, reader.BrowserReader)
            return opened

    # bob is signed out and carol is someone else: both skipped and recorded; alice is used
    opened = asyncio.run(use({"carol": "dave", "alice": "Alice"}))
    assert opened == [("bob", False), ("bob", "closed"), ("carol", False), ("carol", "closed"),
                      ("alice", False), ("alice", "closed")]
    assert "signed out" in reader.read_status(profiles / "bob")["status"]
    assert "wrong account" in reader.read_status(profiles / "carol")["status"]
    assert reader.read_status(profiles / "alice")["status"] == "ok"
    assert reader.burners(profiles)[-1] == "alice"

    for handles, kind, reason in (({}, reader.NoBurner, "burner_unavailable"),
                                  ({"bob": "bob", "_redirect": "https://x.com/account/access"},
                                   reader.ReadError, "challenge"),
                                  ({"bob": "me"}, reader.NoBurner, "burner_unavailable")):
        try:
            asyncio.run(use(handles))
        except kind as exc:
            assert failure_reason(exc) == reason
        else:
            raise AssertionError(f"{handles} was accepted")
    assert "primary" in reader.read_status(profiles / "bob")["status"]

    async def held():  # another process holds every burner
        async with AsyncExitStack() as stack:
            for name in ("alice", "bob", "carol"):
                assert reader._lock(stack, profiles / name)
            await use({"alice": "alice"}, busy_wait=0)  # flock: a second open file contends, even in-process
    try:
        asyncio.run(held())
    except reader.BurnersBusy as exc:
        assert failure_reason(exc) is None  # busy is not a breaker
    else:
        raise AssertionError("a held burner was opened")
    try:
        asyncio.run(use({}, where=tmp_path / "none"))
    except reader.NoBurner as exc:
        assert "login" in str(exc)
    else:
        raise AssertionError("opened without burners")


def _touch(path: Path) -> Path:
    path.touch()
    return path


def test_login_check_and_health(tmp_path: Path) -> None:
    profiles = tmp_path / "p"
    cfg = {"discovery": {"primary_handle": "@me"}}
    got = asyncio.run(reader.login(cfg, profiles=profiles, launch=_named("Burner_1")))
    assert got == "Burner_1" and reader.burners(profiles) == ["burner_1"]
    assert reader.read_status(profiles / "burner_1")["status"] == "ok"
    for handle, signed_in, message in ((None, "me", "primary"), ("other", "someone", "not @other"),
                                       ("bad handle!", "x", "not an X handle"), (None, "burner_1", "already")):
        try:
            asyncio.run(reader.login(cfg, handle, profiles=profiles, launch=_named(signed_in)))
        except SystemExit as exc:
            assert message in str(exc), exc
        else:
            raise AssertionError(f"login accepted {signed_in}")

    (profiles / "burner_2").mkdir()
    results = asyncio.run(reader.check(cfg, profiles=profiles, launch=_launcher({"burner_1": "burner_1"}, [])))
    # the failed `login other` kept its profile folder, so it shows up as a signed-out burner
    assert dict(results) == {"burner_1": "ok", "burner_2": "login required: burner profile burner_2 is signed out",
                             "other": "login required: burner profile other is signed out"}
    assert health.burner_handles(profiles) == {"burner_1", "burner_2", "other"}
    probe = health._burner_probe(profiles)
    assert probe["ok"] and probe["detail"].startswith("1 of 3 discovery burners signed in (")
    assert "burner_2: login required" in probe["detail"]
    assert not health._burner_probe(tmp_path / "none")["ok"]
    assert health.identity_overlap(cfg, health.burner_handles(profiles)) is None


def _named(handle: str):
    async def launch(stack, profile, *, show):
        assert show  # sign-in always opens a visible window
        return Page(handle=handle)
    return launch


def test_worker_cycle_opens_burner_only_when_running() -> None:
    def cycle(state: str, error: Exception | None = None):
        opened, trip = MagicMock(), MagicMock()

        class Opener:
            async def __aenter__(self):
                opened()
                if error:
                    raise error
                return object()

            async def __aexit__(self, *exc):
                return False
        with (patch.object(worker_main, "connect", return_value=MagicMock()),
              patch.object(worker_main, "mode", return_value=state), patch.object(worker_main, "trip", trip),
              patch.object(reader, "open_reader", lambda cfg: Opener())):
            asyncio.run(worker_main._cycle({"discovery": {}}, True))
        return opened.called, [c.args[1] for c in trip.call_args_list]

    assert cycle("PAUSED") == (False, [])  # no browser while paused
    assert cycle("RUNNING", reader.BurnersBusy("busy")) == (True, [])  # busy: skip, no breaker
    assert cycle("RUNNING", reader.NoBurner("none")) == (True, ["burner_unavailable"])
    assert cycle("RUNNING", reader.ReadError("challenge shown by X")) == (True, ["challenge"])


if __name__ == "__main__":
    test_reads_scroll_filter_and_resolve_handles()
    test_refusals_map_to_breakers()
    test_worker_cycle_opens_burner_only_when_running()
    for test in (test_open_reader_rotation_and_identity, test_login_check_and_health):
        with tempfile.TemporaryDirectory() as d:
            test(Path(d))
    print("reader tests passed")

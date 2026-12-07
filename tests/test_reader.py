"""Discovery reader: page reads, breaker mapping, burner rotation, and sign-in. Fake pages; no
browser, no X.

Run standalone:  python tests/test_reader.py
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.common.transport import describe, failure_reason
from services.auditor import main as auditor_main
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
        if self.selector == reader.SEL["classic_layout"]:
            return int(bool(self.page.handle) and not self.page.newer)
        return int("iframe" in self.selector and self.page.captcha)


class Page:
    """`routes` maps a URL path to response batches: the first on load, one more per scroll."""

    def __init__(self, routes=None, handle: str | None = "alice", redirect: str | None = None):
        self.routes, self.handle, self.redirect, self.captcha = routes or {}, handle, redirect, False
        self.newer = False  # X's newer page layout
        self.missing = []  # write hooks the canary finds on no post
        self.url, self.visits, self.listeners, self.batches = "about:blank", [], [], []
        self.mouse = SimpleNamespace(wheel=self._wheel)

    def on(self, event, listener):
        self.listeners.append(listener)

    def remove_listener(self, event, listener):
        self.listeners.remove(listener)

    def locator(self, selector):
        return Locator(self, selector)

    async def evaluate(self, script, arg=None):
        assert script == reader.CANARY_JS and [name for name, _ in arg] == ["like", "bookmark", "repost"]
        return self.missing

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
                       [Response("ListTimeline", [_item(2), _item(3)])],  # the new web app's name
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


def test_new_app_navigates_in_app() -> None:
    """The new app renders a loaded page's first posts as HTML, so reads navigate inside the app;
    a post page still loads directly, and a read the app answers from its cache reloads home first."""
    class NewApp(Page):
        def __init__(self, routes, cached=()):
            super().__init__(routes, handle="bob")
            self.newer, self.inapp, self.cached = True, [], set(cached)

        async def goto(self, url, **kwargs):
            await super().goto(url, **kwargs)
            if "/i/status/" in url:  # X redirects to the author's path
                self.url = url.replace("/i/status/", "/alice/status/")

        async def evaluate(self, script, path):
            self.inapp.append(path)
            if path in self.cached:  # served from the app's cache: no request
                self.cached.discard(path)
                self.url = "https://x.com" + path
                return
            await self.goto("https://x.com" + path)

    search = "/search?q=ai&src=typed_query&f=live"
    page = NewApp({"/search": [[Response("SearchByRawQuery", [_item(1), _item(2)])]],
                   "/alice/status/5": [[Response("TweetDetail", [_item(5), _item(6, reply_to=5)])]],
                   "/i/user/9": [[Response("UserOriginalsTimeline", [_item(3)])]],
                   "/alice/followers": [[Response("followersQuery", [_item(11)])]]}, cached={"/i/user/9"})
    rd = _reader(page)
    assert _run(rd.verify("bob", "me")) == "bob" and rd.newer
    assert [t.id for t in _run(_all(rd.search("ai", limit=2)))] == [1, 2]
    assert [t.id for t in _run(_all(rd.tweet_replies(5, limit=5)))] == [6]  # author learned from a load
    assert [t.id for t in _run(_all(rd.tweet_replies(5, limit=5)))] == [6]  # then remembered
    assert [t.id for t in _run(_all(rd.user_tweets(9, limit=5)))] == [3]
    assert [u.id for u in _run(_all(rd.followers(9, limit=5)))] == [11]
    # each post visit and the cached profile read (retried after a fresh home load) went in-app
    assert page.inapp == [search, "/alice/status/5", "/alice/status/5", "/i/user/9", "/i/user/9", "/alice/followers"]
    assert [v.split("x.com")[1] for v in page.visits] == [
        "/home", search, "/i/status/5", "/home", "/alice/status/5", "/alice/status/5", "/home", "/i/user/9",
        "/alice/followers"]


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
        page = Page(handle=handles.get(profile.name), redirect=handles.get("_redirect"))
        page.newer = profile.name in handles.get("_newer", ())
        return page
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

    # bob gets X's new web app: used like any burner
    opened = asyncio.run(use({"bob": "bob", "carol": "carol", "_newer": ("bob",)}))
    assert opened[:2] == [("bob", False), ("bob", "closed")] and reader.read_status(profiles / "bob")["status"] == "ok"
    assert reader.read_status(profiles / "bob")["app"] == "new web app"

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
    stalled = _launcher({"burner_1": "burner_1"}, [])

    async def stalled_launch(stack, profile, *, show):
        page = await stalled(stack, profile, show=show)

        async def goto(url, **_):
            raise TimeoutError("The command execution timed out")
        page.goto = goto
        return page
    assert asyncio.run(reader.check(cfg, profiles=profiles, launch=stalled_launch))[0] == (
        "burner_1", "x.com did not load for burner profile burner_1 (TimeoutError)")
    asyncio.run(reader.check(cfg, profiles=profiles, launch=_launcher({"burner_1": "burner_1"}, [])))
    seen = reader.read_status(profiles / "burner_1")
    assert (seen["app"], seen["write_hooks"]) == ("classic layout", "ok") and "app" not in reader.read_status(profiles / "burner_2")
    assert health.burner_handles(profiles) == {"burner_1", "burner_2", "other"}
    probe = health._burner_probe(profiles)
    assert probe["ok"] and probe["detail"].startswith("1 of 3 discovery burners signed in (")
    assert "burner_2: login required" in probe["detail"]
    assert not health._burner_probe(tmp_path / "none")["ok"]
    assert health.identity_overlap(cfg, health.burner_handles(profiles)) is None


def test_sign_in_wait_polls_past_one_call_limit() -> None:
    calls = []

    class Slow:
        first = property(lambda self: self)

        async def wait_for(self, state, timeout):
            calls.append(timeout)
            if len(calls) == 1:  # what Pydoll raises when one call passes 60 s
                raise RuntimeError("Command timeout: method=RuntimeMethod.CALL_FUNCTION_ON, timeout=60s")
            if len(calls) == 2:  # a wait left on a replaced page never returns
                await asyncio.sleep(3600)

        async def inner_text(self):
            return "Me\n@late_signer"

    page = type("P", (), {"locator": lambda self, sel: Slow()})()
    with patch.object(reader, "STEP_MS", 100):
        assert asyncio.run(reader.signed_in_handle(page, wait_ms=600_000)) == "late_signer"
    assert calls == [100, 100, 100]
    assert asyncio.run(reader.signed_in_handle(Page(handle=None))) is None


def test_handle_from_profile_link_when_sidebar_collapsed() -> None:
    class Narrow:
        first = property(lambda self: self)

        def __init__(self, selector):
            self.selector = selector

        async def wait_for(self, state, timeout):
            pass

        async def inner_text(self):
            return ""  # the collapsed account button shows only the avatar

        async def count(self):
            return 1

        async def get_attribute(self, name):
            return "/Boris_1" if "Profile_Link" in self.selector else None

    page = type("P", (), {"locator": lambda self, sel: Narrow(sel)})()
    assert asyncio.run(reader.signed_in_handle(page)) == "Boris_1"


def test_graphql_hosts() -> None:
    assert reader.GRAPHQL.match("https://x.com/i/api/graphql/abc/SearchTimeline?v=1")[1] == "SearchTimeline"
    assert reader.GRAPHQL.match("https://api.x.com/graphql/SsDA/HomeTimeline")[1] == "HomeTimeline"  # newer layout
    assert not reader.GRAPHQL.match("https://evil.example/x.com/i/api/graphql/abc/SearchTimeline")


def test_capture_saves_api_responses(tmp_path: Path) -> None:
    profiles = _profiles(tmp_path / "p", "burner_1")
    newer = Response("SearchByRawQuery", [1])
    newer.url = "https://api.x.com/graphql/QpEa/SearchByRawQuery?variables=%7B%7D"
    timeline = Response("timeline", [2])
    timeline.url = "https://api.x.com/1.1/flow/timeline.json?count=20"
    noise = Response("asset")
    noise.url = "https://abs.twimg.com/x-web/app.js"

    class Raw(Response):  # a body that is not JSON is kept raw; a preflight with no body is skipped
        def __init__(self, op, raw):
            super().__init__(op)
            self.url, self.raw = f"https://api.x.com/1.1/flow/{op}.json", raw
            del self.body  # the base fake keeps its JSON in an attribute named like the method

        async def json(self):
            raise ValueError("Response body is not valid JSON")

        async def body(self):
            return self.raw

    class Browsing(Page):
        async def content(self):
            return f"<html>{self.url}</html>"

        async def evaluate(self, script):
            return ["/Other/status/1", "/x/status/42", "/X/status/42/analytics"]

    page = Browsing({"/search": [[newer, noise, Raw("preflight", b"")]], "/X": [[timeline, Raw("stream", b"\x08\x01")]], "/x/status/42": [[Response("TweetDetail")]]},
                    handle="burner_1")
    page.newer = True  # capture works on either app

    async def launch(stack, profile, *, show):
        assert not show
        return page
    folder = asyncio.run(reader.capture({"discovery": {"search_terms": ["ai"]}}, profiles=profiles,
                                        out=tmp_path / "c", launch=launch, pause=_no_pause))
    saved = sorted(str(f.relative_to(folder)) for f in folder.rglob("*.json"))
    assert (folder / "search/page.html").read_text().startswith("<html>https://x.com/search")
    assert saved == ["post/00-TweetDetail.json", "profile/00-timeline.json", "profile/01-stream.json",
                     "search/00-SearchByRawQuery.json"]
    assert json.loads((folder / "profile/01-stream.json").read_text())["raw_base64"] == "CAE="
    assert json.loads((folder / "search/00-SearchByRawQuery.json").read_text())["body"] == {"items": [1]}
    assert [v.split("x.com")[1] for v in page.visits][1:] == [
        "/search?q=ai&src=typed_query&f=live", "/X", "/x/status/42", "/X/followers", "/X/following"]
    assert not page.listeners and stat.S_IMODE((folder / "post").stat().st_mode) == 0o700
    for bad in ({"burner": "nobody"}, {"handle": "bad handle"}):
        try:
            asyncio.run(reader.capture({}, profiles=profiles, out=tmp_path / "c", launch=launch, **bad))
            raise AssertionError(bad)
        except SystemExit:
            pass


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
    assert cycle("RUNNING", reader.XUnreachable("x.com did not load")) == (True, [])  # offline: skip

    class Unreachable:
        async def __aenter__(self):
            raise reader.XUnreachable("x.com did not load")

        async def __aexit__(self, *exc):
            return False
    tripped = MagicMock()
    with (patch.object(auditor_main, "connect", return_value=MagicMock()), patch.object(auditor_main, "_maybe_trip", tripped),
          patch.object(reader, "open_reader", lambda cfg: Unreachable())):
        asyncio.run(auditor_main.run_once({}))
    tripped.assert_not_called()  # the auditor skips an offline pass too
    assert cycle("RUNNING", reader.ReadError("challenge shown by X")) == (True, ["challenge"])


def test_offline_skips_instead_of_pausing(tmp_path: Path) -> None:
    """x.com failing to load on every burner (Wi-Fi down after sleep) skips the cycle; a signed-out
    burner among them still fails closed."""
    profiles = _profiles(tmp_path / "p", "alice", "bob")

    def launcher(handles, stalled):
        base = _launcher(handles, [])

        async def launch(stack, profile, *, show):
            page = await base(stack, profile, show=show)
            if profile.name in stalled:
                async def goto(url, **_):
                    raise TimeoutError("net::ERR_INTERNET_DISCONNECTED")
                page.goto = goto
            return page
        return launch

    async def use(handles, stalled):
        async with reader.open_reader({"discovery": {"primary_handle": "@me"}}, profiles=profiles,
                                      launch=launcher(handles, stalled)):
            pass

    for stalled, signed_in, error in (({"alice", "bob"}, {"alice": "alice", "bob": "bob"}, reader.XUnreachable),
                                      ({"alice"}, {"alice": "alice"}, reader.NoBurner)):  # bob signed out
        try:
            asyncio.run(use(signed_in, stalled))
        except Exception as exc:
            assert type(exc) is error, exc
        else:
            raise AssertionError("open_reader succeeded")
    assert failure_reason(reader.XUnreachable("x.com did not load for any discovery burner (x)")) is None


def test_describe_names_place_not_message() -> None:
    """Error logs say where TwiX code failed but never the message, which can hold secrets."""
    def inner():
        raise TimeoutError("token=SECRET at https://x.com")
    try:
        inner()
    except TimeoutError as exc:
        text = describe(exc)
    assert text.startswith("TimeoutError at test_reader.py:") and " < test_reader.py:" in text
    assert "SECRET" not in text and describe(ValueError("x")) == "ValueError"


if __name__ == "__main__":
    test_describe_names_place_not_message()
    with tempfile.TemporaryDirectory() as d:
        test_offline_skips_instead_of_pausing(Path(d))
    test_reads_scroll_filter_and_resolve_handles()
    test_refusals_map_to_breakers()
    test_new_app_navigates_in_app()
    test_worker_cycle_opens_burner_only_when_running()
    test_sign_in_wait_polls_past_one_call_limit()
    test_handle_from_profile_link_when_sidebar_collapsed()
    test_graphql_hosts()
    for test in (test_open_reader_rotation_and_identity, test_login_check_and_health,
                 test_capture_saves_api_responses):
        with tempfile.TemporaryDirectory() as d:
            test(Path(d))
    print("reader tests passed")

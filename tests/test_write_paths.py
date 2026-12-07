"""Write paths: executor selection and exit codes, the browser adapter's pure helpers, and the
extension relay (adapter <-> dashboard <-> extension) on a temporary database. No browser, no X.

Run standalone:  python tests/test_write_paths.py
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")]

import browser_adapter
import init_db
import browser_service
import extension_adapter
from test_executor import REPLY, _execute
from test_scheduler import CFG, NOW, _add, _con

from services.common import config
from services.dashboard import editable, relay
from services.dashboard.read import ApiError
from services.operator import executor, health, scheduler


def test_executor_paths_and_codes() -> None:
    browser = {"execution": {"browser": {"media_upload_verified": True}}}
    assert executor.write_path(browser) == "browser" and executor.media_upload_ready(browser)
    assert not executor.media_upload_ready({"execution": {**browser["execution"], "write_path": "extension"}})
    assert _execute(REPLY, stdout='{"tweet_id":456}', cfg={"execution": {"write_path": "extension"}},
                    argv=[sys.executable, str(ROOT / "scripts/extension_adapter.py"), "reply", "123", "", REPLY["content"]],
                    expected_timeout=200) == {"tweet_id": "456"}
    # exit 3: nothing sent, retry later; exit 4: nothing sent, pause with the reason
    assert _execute(REPLY, returncode=3) == {"blocked": "write_path_unavailable", "trip": False}
    assert _execute(REPLY, returncode=4, stderr="login required") == {"blocked": "expired_cookie", "trip": True}
    assert _execute(REPLY, returncode=4, stderr="challenge shown") == {"blocked": "challenge", "trip": True}
    assert _execute(REPLY, returncode=4, stderr="wrong account") == {"blocked": "write_refused", "trip": True}


def test_scheduler_pauses_on_refused_write(tmp_path: Path) -> None:
    with closing(_con(tmp_path)) as con:
        qid = _add(con, action_type="post", content="An original thought")
        con.commit()
        result = scheduler.dispatch_one(con, CFG, lambda *_: {"blocked": "expired_cookie", "trip": True}, NOW)
        assert result["status"] == "expired_cookie"
        assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "APPROVED"
        assert con.execute("SELECT mode FROM system_state").fetchone()[0] == "PAUSED"


def test_browser_adapter_helpers() -> None:
    job = browser_adapter.parse_args(["reply", "123", "", "Hi & bye?"])
    assert browser_adapter.url_for(job) == "https://x.com/intent/post?in_reply_to=123&text=Hi%20%26%20bye%3F"
    assert browser_adapter.url_for(browser_adapter.parse_args(["follow", "", "77", ""])) == "https://x.com/i/user/77"
    assert browser_adapter.url_for(browser_adapter.parse_args(["like", "9", "", ""])) == "https://x.com/i/status/9"
    assert browser_adapter.parse_args(["check"])["action"] == "check"
    for bad in (["like", "abc"], ["follow", "", ""], ["post", "", "", " "], ["like", "9", "", "", "/x.png"], ["rm"]):
        try:
            browser_adapter.parse_args(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    assert browser_adapter.challenged("https://x.com/account/access?x=1") and browser_adapter.challenged("https://x.com/i/flow/login")
    assert not browser_adapter.challenged("https://x.com/loginfo") and not browser_adapter.challenged("https://x.com/home")
    payload = {"data": {"create_tweet": {"tweet_results": {"result": {"rest_id": "1900"}}}}}
    assert browser_adapter.created_id(payload) == "1900" and browser_adapter.created_id({"data": {}}) is None
    assert browser_adapter.status_id("/me/status/42/photo/1") == "42" and browser_adapter.status_id(None) is None
    assert browser_adapter.main(["like", "x"]) == 4  # bad input pauses, nothing launched
    launched = AssertionError("launched")
    for cfg in ({"execution": {"dry_run": True}}, {"execution": {"dry_run": False}}):  # dry run; live but by hand
        with (patch.object(browser_adapter, "settings", return_value=("me", cfg)),
              patch("services.common.db.connect", lambda: sqlite3.connect(":memory:")),
              patch.object(browser_adapter, "browser_page", side_effect=launched)):
            assert browser_adapter.main(["like", "123"]) == 3  # refused before any browser starts
            assert browser_adapter.main(["check"]) == 1  # checks are not gated: it reached the browser
        with (patch("services.common.config.settings", return_value=cfg),
              patch("services.common.db.connect", lambda: sqlite3.connect(":memory:")),
              patch.object(extension_adapter, "run", side_effect=launched)):
            assert extension_adapter.main(["post", "", "", "hi"]) == 3


def test_browser_engine_settings(tmp_path: Path) -> None:
    on = lambda **browser: {"execution": {"browser": browser}}
    assert config.browser_engine({}) == "pydoll" and config.browser_engine(on(engine="cloakbrowser")) == "cloakbrowser"
    assert config.browser_engine(on(engine="selenium")) is None
    assert config.browser_cdp_url(on()) is None
    assert config.browser_cdp_url(on(cdp_url="http://127.0.0.1:9222/")) == "http://127.0.0.1:9222"
    for bad in ("http://0.0.0.0:9222", "http://192.168.1.5:9222", "https://127.0.0.1:9222",
                "http://127.0.0.1", "http://localhost.evil.com:9222", "http://u:p@127.0.0.1:9222"):
        for check in (lambda: config.browser_cdp_url(on(cdp_url=bad)),
                      lambda: editable.clean("execution.browser.cdp_url", bad)):
            try:
                check()
                raise AssertionError(bad)
            except ValueError:
                pass
    assert editable.clean("execution.browser.cdp_url", "") is None
    try:
        browser_adapter.browser_options(on(engine="selenium"))
        raise AssertionError("unknown engine accepted")
    except browser_adapter.Stop as exc:
        assert exc.code == browser_adapter.PAUSE
    live = {"discovery": {"primary_handle": "me"}, "execution": {"dry_run": False, "live_without_telegram": True,
                                                                 "browser": {"engine": "pydoll"}}}
    with patch.object(health.importlib.util, "find_spec", lambda name: None):
        assert "pydoll is missing: pip install -r requirements.txt" in health.live_probe(live, False)["detail"]
    live["execution"]["browser"] = {"cdp_url": "http://10.0.0.2:9222"}
    with patch.object(health.importlib.util, "find_spec", lambda name: object()):
        assert "loopback" in health.live_probe(live, False)["detail"]

    # One browser per profile: installed Chrome (pydoll) or CloakBrowser, never both.
    profile = tmp_path / "profile"
    browser_adapter.pin_browser(profile, "pydoll")
    browser_adapter.pin_browser(profile, "pydoll")
    assert (profile / browser_adapter.BROWSER_MARK).read_text().strip() == "chrome"
    try:
        browser_adapter.pin_browser(profile, "cloakbrowser")
        raise AssertionError("browser switched on one profile")
    except browser_adapter.Stop as exc:
        assert exc.code == browser_adapter.PAUSE and "new execution.browser.profile_dir" in str(exc)
    assert (profile / browser_adapter.BROWSER_MARK).read_text().strip() == "chrome"  # a refusal changes nothing
    browser_adapter.pin_browser(tmp_path / "server", "cloakbrowser")
    try:
        browser_adapter.pin_browser(tmp_path / "server", "pydoll")
        raise AssertionError("CloakBrowser profile reused by Chrome")
    except browser_adapter.Stop:
        pass

    # Start failures never send: a missing engine retries later, a license denial pauses.
    class CloakBrowserLicenseError(Exception):
        pass
    cfg = {"execution": {"browser": {"engine": "cloakbrowser", "profile_dir": str(tmp_path / "server")}}}
    for raised, code in ((ImportError(), browser_adapter.NOT_SENT), (CloakBrowserLicenseError(), browser_adapter.PAUSE),
                         (OSError(), browser_adapter.NOT_SENT)):
        def fail(*_args, error=raised):
            raise error
        with patch.object(browser_adapter, "start_page", fail):
            try:
                with browser_adapter.browser_page(cfg, show=False):
                    raise AssertionError("page yielded")
            except browser_adapter.Stop as exc:
                assert exc.code == code, (raised, exc)


class FakeLocator:
    """`boxes` are returned in turn (the last one repeats); `hit` is whether it sits under the pointer."""
    def __init__(self, *boxes, hit=True):
        self.boxes, self.hit, self.clicked, self.scrolled = list(boxes), hit, False, False

    def click(self):
        self.clicked = True

    def scroll_into_view_if_needed(self):
        self.scrolled = True

    def bounding_box(self):
        return self.boxes.pop(0) if len(self.boxes) > 1 else self.boxes[0]

    def evaluate(self, script, arg):
        assert "elementFromPoint" in script
        return self.hit


def test_humanized_click() -> None:
    """The pointer moves along a curve, then presses only on a settled control still under it."""
    events = []

    class Mouse:
        def move(self, x, y, humanize=False):
            events.append(("move", x, y, humanize))

        def down(self):
            events.append(("down",))

        def up(self):
            events.append(("up",))

    pydoll_page = type("Page", (), {"tab": type("Tab", (), {"mouse": Mouse()})()})()
    still = {"x": 10, "y": 20, "width": 100, "height": 40}
    moved = {"x": 10, "y": 300, "width": 100, "height": 40}
    with patch.object(browser_adapter.time, "sleep"), patch.object(browser_adapter, "pause"):
        button = FakeLocator(still, moved, moved)  # media loads and pushes it once, then it settles
        browser_adapter.click(pydoll_page, button)
        (_, x, y, humanize), down, up = events
        assert humanize and button.scrolled and not button.clicked and 10 < x < 110 and 300 < y < 340
        assert (down, up) == (("down",), ("up",))
        for locator, reason in ((FakeLocator(None), "no size"), (FakeLocator(still, hit=False), "covered"),
                                (FakeLocator(*[dict(still, y=n) for n in range(30)]), "kept moving")):
            events.clear()
            try:
                browser_adapter.click(pydoll_page, locator)
                raise AssertionError(reason)
            except browser_adapter.Stop as exc:
                assert exc.code == browser_adapter.NOT_SENT and not any(e[0] == "down" for e in events), reason
    plain = FakeLocator(None)
    browser_adapter.click(object(), plain)  # CloakBrowser pages click directly
    assert plain.clicked


def test_focus_emulation() -> None:
    sent = []
    page = type("Page", (), {"tab": type("Tab", (), {"execute_command": lambda self, c: sent.append(c)})()})()
    assert browser_adapter.focus(page, "pydoll") is page
    assert sent == [{"method": "Emulation.setFocusEmulationEnabled", "params": {"enabled": True}}]
    assert browser_adapter.focus(object(), "cloakbrowser")  # Playwright already does it; no tab touched
    assert len(sent) == 1


def test_guard_layouts() -> None:
    """Classic layout: handle from the account button. New web app: language-neutral icon hook and
    handle from the profile link. Either way another account pauses before any click."""
    class Loc:
        def __init__(self, found):
            self.found = found
        first = property(lambda self: self)

        def wait_for(self, state, timeout):
            if not self.found:
                raise TimeoutError

        def count(self):
            return int(bool(self.found))

        def inner_text(self):
            return self.found.get("text", "")

        def get_attribute(self, name):
            return self.found.get("href")

    def page(elements):
        def locator(self, selector):
            return Loc(next((v for k, v in elements.items() if k in selector), None))
        return type("Page", (), {"url": "https://x.com/home", "locator": locator})()

    classic = page({"SideNav_AccountSwitcher_Button": {"text": "Me\n@me"}})
    assert browser_adapter.guard(classic, "me") == "me"
    newer = page({"icon-person": {"text": "Profile", "href": "/me"}})
    assert browser_adapter.signed_in_handle(newer) == "me"
    assert browser_adapter.guard(newer, "me") == "me"
    try:
        browser_adapter.guard(newer, "other")
        raise AssertionError("guard passed")
    except browser_adapter.Stop as exc:
        assert exc.code == browser_adapter.PAUSE and "wrong account" in str(exc), exc


def test_writes_confirmed_by_x_response() -> None:
    """Both apps' write calls match; preflights do not; X's refusal pauses; no response falls back
    to the page state."""
    class Response:
        def __init__(self, url, method="POST", status=200, body=None):
            self.url, self.status, self.body = url, status, body if body is not None else {"data": {}}
            self.request = type("Request", (), {"method": method})()

        def json(self):
            return self.body

    match = browser_adapter.write_response
    assert match("post")(Response("https://x.com/i/api/graphql/a1/CreateTweet"))  # classic
    assert match("post")(Response("https://api.x.com/graphql/b2/createTweetNoteTweetMutation"))  # new app
    assert not match("post")(Response("https://api.x.com/graphql/b2/CreateTweet", method="OPTIONS"))
    assert not match("post")(Response("https://api.x.com/graphql/c3/CreateTweetDraft"))
    assert match("bookmark")(Response("https://api.x.com/graphql/d4/BookmarkAdd"))
    assert match("bookmark")(Response("https://x.com/i/api/graphql/d4/CreateBookmark"))
    assert match("follow")(Response("https://api.x.com/1.1/friendships/create.json"))
    assert not match("follow")(Response("https://api.x.com/1.1/friendships/destroy.json"))
    note = {"data": {"notetweet_create": {"tweet_results": {"result": {"rest_id": "1901"}}}}}
    assert browser_adapter.created_id(note) == "1901"

    class Wait:
        def __init__(self, response):
            self.value = response

        def __enter__(self):
            if self.value is None:
                raise TimeoutError
            return self

        def __exit__(self, *exc):
            return False

    def page(response):
        return type("Page", (), {"expect_response": lambda self, pred, timeout: Wait(response),
                                 "locator": lambda self, sel: type("L", (), {"first": None})()})()

    with patch.object(browser_adapter, "click"), patch.object(browser_adapter, "visible", lambda loc, ms=0: loc == "done"):
        ok = Response("https://api.x.com/graphql/e5/FavoriteTweet")
        assert browser_adapter.toggle(page(ok), "like", "button", "not-yet") == {"ok": True}
        refused = Response("https://api.x.com/graphql/e5/FavoriteTweet", body={"errors": [{"code": 139}]})
        try:
            browser_adapter.toggle(page(refused), "like", "button", "done")
            raise AssertionError("refusal passed")
        except browser_adapter.Stop as exc:
            assert exc.code == browser_adapter.PAUSE and "refused the like" in str(exc)
        for status in (503, 502):  # a 5xx after the click: X may have taken it, so never "not sent"
            try:
                browser_adapter.toggle(page(Response("https://api.x.com/graphql/e5/FavoriteTweet", status=status)),
                                       "like", "button", "done")
                raise AssertionError("5xx passed")
            except browser_adapter.Unconfirmed as exc:
                assert f"HTTP {status}" in str(exc)
        try:
            browser_adapter.toggle(page(Response("https://api.x.com/graphql/e5/FavoriteTweet", status=429)),
                                   "like", "button", "done")
            raise AssertionError("429 passed")
        except browser_adapter.Stop as exc:
            assert exc.code == browser_adapter.PAUSE  # a 4xx is X refusing: nothing was made
        assert browser_adapter.toggle(page(None), "like", "button", "done") == {"ok": True}
        assert browser_adapter.toggle(page(None), "like", "button", "not-yet") == {"error": "like not confirmed"}
    moved = browser_adapter.Stop(browser_adapter.NOT_SENT, "moved")
    with patch.object(browser_adapter, "click", side_effect=moved):  # nothing pressed: not "unconfirmed"
        try:
            browser_adapter.toggle(page(ok), "like", "button", "done")
            raise AssertionError("stop swallowed")
        except browser_adapter.Stop as exc:
            assert exc is moved


def test_check_records_app_and_hook_canary() -> None:
    """`check` records which X app the primary gets and pauses when a write hook matches no post."""
    def page(classic, missing):
        loc = type("L", (), {"count": lambda self: int(classic), "first": property(lambda self: self)})()
        return type("Page", (), {"locator": lambda self, sel: loc,
                                 "evaluate": lambda self, js, arg: missing})()

    with tempfile.TemporaryDirectory() as tmp, patch.object(browser_adapter, "PRIMARY_STATUS", Path(tmp) / "s.json"), \
            patch.object(browser_adapter, "visible", lambda loc, ms=0: True):
        got = browser_adapter.check_hooks(page(False, []), "me")
        assert got == {"ok": True, "username": "me", "app": "new web app", "write_hooks": "ok"}
        assert '"app": "new web app"' in browser_adapter.PRIMARY_STATUS.read_text()
        assert browser_adapter.check_hooks(page(True, None), "me")["write_hooks"] == "not checked (no post shown)"
        try:
            browser_adapter.check_hooks(page(True, ["like", "repost"]), "me")
            raise AssertionError("missing hooks passed")
        except browser_adapter.Stop as exc:
            assert exc.code == browser_adapter.PAUSE and "(like, repost)" in str(exc)
        assert "missing: like, repost" in browser_adapter.PRIMARY_STATUS.read_text()


def test_new_app_hooks_format() -> None:
    """Hooks format with each placeholder they use, and the follow hook needs the handle."""
    sel = browser_adapter.SEL
    hooks = {"user_id": "7", "handle": "ada", "tweet_id": "9"}
    for key, value in sel.items():
        assert "{" not in value.format(**hooks), key
    assert "[aria-label$='@ada' i]" in sel["follow"].format(**hooks)
    assert "data-engagement-action='like'" in sel["like"] and "aria-pressed='true'" in sel["liked"]


def test_keep_open() -> None:
    impl = lambda: type("Impl", (), {})()
    existing, ours = impl(), impl()
    wrap = lambda i: type("Facade", (), {"_impl": i})()
    context = wrap(type("Ctx", (), {"_pages": [existing, ours]})())
    browser_adapter.keep_open(context, [wrap(existing)])
    assert context._impl._pages == [ours]  # only TwiX's own tab closes on disconnect


def test_browser_service_helpers(tmp_path: Path) -> None:
    args = browser_service.chrome_args(tmp_path, 9222, offscreen=True)
    assert f"--user-data-dir={tmp_path}" in args and "--remote-debugging-address=127.0.0.1" in args
    assert browser_service.OFFSCREEN in args and args[-1] == "https://x.com/home"
    assert not any("automation" in a for a in args)
    assert browser_service.next_wait(20, lambda lo, hi: lo) == 960 and browser_service.next_wait(1, lambda lo, hi: hi) == 360
    assert browser_service.serve({"execution": {"browser": {}}}) == 2  # no cdp_url: refuses, starts nothing
    db = tmp_path / "state.db"
    init_db.init(db)
    browser_service.pause_twix("browser_adapter: write hooks not found on X's classic layout (like)", db)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT mode, breaker_reason FROM system_state").fetchone() == ("PAUSED", "write_refused")


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def test_extension_relay(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    cfg = {"discovery": {"primary_handle": "@me"}, "execution": {"extension_primary_id": "22"}}
    with closing(_con(tmp_path)) as con, patch.object(relay, "datetime") as fake_dt:
        assert config.extension_primary_id(cfg) == "22"
        assert config.extension_primary_id({"execution": {"extension_primary_id": 44}}) == "44"
        assert config.extension_primary_id({"execution": {"extension_primary_id": "bad"}}) is None
        assert config.extension_primary_id({}) is None
        clock = Clock()
        fake_dt.now = lambda tz=None: clock.now
        job = extension_adapter.parse_args(["reply", "123", "", "hello"])

        def extension(outcome):
            def step(_seconds):
                if step.done:
                    clock.now += timedelta(seconds=1)
                    return
                step.done = True
                try:
                    relay.claim(con, cfg, {"twid": "u%3D33"})  # a burner profile never gets jobs
                    raise AssertionError("burner claimed a job")
                except ApiError as exc:
                    assert exc.status == 403
                claimed = relay.claim(con, cfg, {"twid": "u%3D22"})["job"]
                assert claimed["action"] == "reply" and claimed["handle"] == "me" and claimed["content"] == "hello"
                if outcome is not None:
                    relay.result(con, {"id": claimed["id"], **outcome})
            step.done = False
            return step

        run = lambda outcome: extension_adapter.run(con, job, clock=clock, sleep=extension(outcome))
        assert run({"tweet_id": "555"}) == (0, '{"tweet_id": "555"}')
        assert run({"error": "challenge shown by X", "not_sent": True, "pause": True})[0] == 4
        assert run({"error": "post not shown", "not_sent": True})[0] == 3
        assert run({"error": "sent but no post ID seen"})[0] == 1
        assert run(None)[0] == 1  # claimed, never answered: outcome unknown
        try:
            relay.result(con, {"id": 1, "tweet_id": "556"})  # a finished job cannot change
            raise AssertionError("result accepted twice")
        except ApiError as exc:
            assert exc.status == 409

        # Chrome closed: nothing claims the job, so it is withdrawn and can never run late.
        def idle(_seconds):
            clock.now += timedelta(seconds=30)
        assert extension_adapter.run(con, job, clock=clock, sleep=idle)[0] == 3
        assert relay.claim(con, cfg, {"twid": "u%3D22"}) == {"job": None}
        assert con.execute("SELECT status FROM browser_jobs ORDER BY id DESC").fetchone()[0] == "WITHDRAWN"
    assert extension_adapter.main(["post", "", "", "hi", "/a.png"]) == 4  # no media on this path


if __name__ == "__main__":
    test_executor_paths_and_codes()
    test_browser_adapter_helpers()
    test_humanized_click()
    test_keep_open()
    test_focus_emulation()
    test_guard_layouts()
    test_writes_confirmed_by_x_response()
    test_check_records_app_and_hook_canary()
    test_new_app_hooks_format()
    for test in (test_scheduler_pauses_on_refused_write, test_extension_relay, test_browser_engine_settings,
                 test_browser_service_helpers):
        with tempfile.TemporaryDirectory() as d:
            test(Path(d))
    print("write path tests passed")

"""Write paths: executor selection and exit codes, the Patchright adapter's pure helpers, and the
extension relay (adapter <-> dashboard <-> extension) on a temporary database. No browser, no X.

Run standalone:  python tests/test_write_paths.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")]

import asyncio

import browser_adapter
import browser_service
import extension_adapter
import zendriver_page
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
    assert not executor.media_upload_ready({"execution": {"xactions": {"media_upload_verified": True}}})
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


def test_browser_engine_settings(tmp_path: Path) -> None:
    on = lambda **browser: {"execution": {"browser": browser}}
    assert config.browser_engine({}) == "zendriver" and config.browser_engine(on(engine="patchright")) == "patchright"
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
                                                                 "browser": {"engine": "zendriver"}}}
    with patch.object(health.importlib.util, "find_spec", lambda name: None):
        assert "zendriver is missing: pip install -r requirements.txt" in health.live_probe(live, False)["detail"]
    live["execution"]["browser"] = {"cdp_url": "http://10.0.0.2:9222"}
    with patch.object(health.importlib.util, "find_spec", lambda name: object()):
        assert "loopback" in health.live_probe(live, False)["detail"]

    # One browser per profile: Patchright and Zendriver share Chrome; CloakBrowser needs its own.
    profile = tmp_path / "profile"
    browser_adapter.pin_browser(profile, "patchright")
    browser_adapter.pin_browser(profile, "zendriver")
    assert (profile / browser_adapter.BROWSER_MARK).read_text().strip() == "chrome"
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "Local State").write_text("{}")
    for path in (profile, legacy):
        try:
            browser_adapter.pin_browser(path, "cloakbrowser")
            raise AssertionError("browser switched on one profile")
        except browser_adapter.Stop as exc:
            assert exc.code == browser_adapter.PAUSE and "new execution.browser.profile_dir" in str(exc)
    assert not (legacy / browser_adapter.BROWSER_MARK).exists()  # a refusal changes nothing
    browser_adapter.pin_browser(legacy, "zendriver")
    assert (legacy / browser_adapter.BROWSER_MARK).read_text().strip() == "chrome"
    browser_adapter.pin_browser(tmp_path / "server", "cloakbrowser")
    try:
        browser_adapter.pin_browser(tmp_path / "server", "zendriver")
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


class FakeTab:
    """Answers the shim's JS probes from a fixed element box; records native input."""

    def __init__(self, box):
        self.box, self.events = box, []

    async def evaluate(self, expression):
        if "getBoundingClientRect" in expression:
            return self.box
        if "getClientRects" in expression:
            return self.box is not None
        return self.box is not None if "return !!el" in expression else None

    async def mouse_move(self, x, y):
        self.events.append(("move", x, y))

    async def mouse_click(self, x, y):
        self.events.append(("click", x, y))


def test_zendriver_page() -> None:
    loop = asyncio.new_event_loop()
    try:
        tab = FakeTab([10, 20, 100, 40])
        page = zendriver_page.Page(loop, tab)
        button = page.locator("article").first.locator("[data-testid='like']")
        assert button.chain == ["article", "[data-testid='like']"] and button.count() == 1
        button.wait_for(timeout=1_000)
        button.click()
        (_, mx, my), (kind, x, y) = tab.events
        assert kind == "click" and (mx, my) == (x, y) and 10 < x < 110 and 20 < y < 60
        missing = zendriver_page.Page(loop, FakeTab(None)).locator("#gone")
        assert missing.count() == 0
        try:
            missing.wait_for(timeout=300)
            raise AssertionError("wait_for did not time out")
        except TimeoutError:
            pass
        try:
            missing.click()
            raise AssertionError("clicked a missing element")
        except RuntimeError:
            pass
    finally:
        loop.close()


def test_browser_service_helpers(tmp_path: Path) -> None:
    args = browser_service.chrome_args(tmp_path, 9222, offscreen=True)
    assert f"--user-data-dir={tmp_path}" in args and "--remote-debugging-address=127.0.0.1" in args
    assert browser_service.OFFSCREEN in args and args[-1] == "https://x.com/home"
    assert not any("automation" in a for a in args)
    assert browser_service.next_wait(20, lambda lo, hi: lo) == 960 and browser_service.next_wait(1, lambda lo, hi: hi) == 360
    assert browser_service.serve({"execution": {"browser": {}}}) == 2  # no cdp_url: refuses, starts nothing


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def test_extension_relay(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    roles = tmp_path / "data/sessions.json"
    roles.write_text(json.dumps({"22": {"role": "primary", "handle": "me"}, "33": {"role": "burner", "handle": "b"}}))
    cfg = {"discovery": {"primary_handle": "@me"}}
    with closing(_con(tmp_path)) as con, patch.object(config, "ROOT", tmp_path), \
            patch.object(relay, "datetime") as fake_dt:
        assert config.extension_primary_id(cfg) == "22"
        assert config.extension_primary_id({"execution": {"extension_primary_id": "44"}}) == "44"
        assert config.extension_primary_id({"execution": {"extension_primary_id": "bad"}}) is None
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
    test_zendriver_page()
    for test in (test_scheduler_pauses_on_refused_write, test_extension_relay, test_browser_engine_settings,
                 test_browser_service_helpers):
        with tempfile.TemporaryDirectory() as d:
            test(Path(d))
    print("write path tests passed")

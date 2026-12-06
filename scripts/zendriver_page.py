"""Zendriver engine for scripts/browser_adapter.py.

Exposes the small synchronous, Playwright-shaped page surface that browser_adapter.act() uses,
so every engine runs the same X steps. Zendriver talks raw CDP to the installed Google Chrome:
no Playwright driver and no injected helper scripts. Clicks and keys are CDP Input events,
which pages see as trusted input. Selectors are plain CSS (`:has()` included).
"""
from __future__ import annotations

import asyncio
import json
import random
import re
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

# Resolve a locator chain (outer CSS -> inner CSS) to its first element, or null.
FIND = "((chain) => chain.reduce((root, s) => root && root.querySelector(s), document))"
VISIBLE = ("!!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden'")


class Response:
    def __init__(self, body: str):
        self.body = body

    def json(self):
        return json.loads(self.body)


class Expectation:
    value: Response | None = None


class Locator:
    """A lazy CSS chain. `.first` is itself: every method acts on the first match."""

    def __init__(self, page: "Page", chain: list[str]):
        self.page, self.chain = page, chain

    @property
    def first(self) -> "Locator":
        return self

    def locator(self, selector: str) -> "Locator":
        return Locator(self.page, [*self.chain, selector])

    def _eval(self, body: str):
        return self.page.evaluate(f"(() => {{ const el = {FIND}({json.dumps(self.chain)}); {body} }})()")

    def count(self) -> int:
        """0 or 1: callers only test whether a match exists."""
        return 1 if self._eval("return !!el;") else 0

    def wait_for(self, state: str = "visible", timeout: float = 30_000) -> None:
        check = VISIBLE if state == "visible" else "!!el"

        async def poll():
            while not await self.page.tab.evaluate(
                    f"(() => {{ const el = {FIND}({json.dumps(self.chain)}); return {check}; }})()"):
                await asyncio.sleep(0.25)
        try:
            self.page.run(asyncio.wait_for(poll(), timeout / 1000))
        except asyncio.TimeoutError:
            raise TimeoutError(f"{self.chain[-1]} not {state}") from None

    def inner_text(self) -> str:
        return self._eval("if (!el) throw new Error('no element'); return el.innerText;") or ""

    def get_attribute(self, name: str) -> str | None:
        return self._eval(f"return el ? el.getAttribute({json.dumps(name)}) : null;")

    def click(self) -> None:
        box = self._eval("if (!el) return null; el.scrollIntoView({block: 'center'});"
                         "const r = el.getBoundingClientRect(); return [r.x, r.y, r.width, r.height];")
        if not box or box[2] <= 0 or box[3] <= 0:
            raise RuntimeError(f"{self.chain[-1]} not clickable")
        x = box[0] + box[2] * random.uniform(0.35, 0.65)
        y = box[1] + box[3] * random.uniform(0.35, 0.65)
        self.page.run(self.page.tab.mouse_move(x, y))
        self.page.run(self.page.tab.mouse_click(x, y))

    def set_input_files(self, paths: list[str]) -> None:
        if len(self.chain) != 1:
            raise ValueError("file inputs are looked up from the page")
        element = self.page.run(self.page.tab.query_selector(self.chain[0]))
        if element is None:
            raise RuntimeError("file input not found")
        self.page.run(element.send_file(*paths))


class Keyboard:
    def __init__(self, page: "Page"):
        self.page = page

    def type(self, text: str, delay: float = 0) -> None:
        from zendriver import cdp
        from zendriver.core.keys import KeyEvents, KeyPressEvent

        for char in text:
            for event in KeyEvents.from_text(char, KeyPressEvent.CHAR):
                self.page.run(self.page.tab.send(cdp.input_.dispatch_key_event(**event)))
            if delay:
                self.page.run(asyncio.sleep(delay / 1000))

    def press(self, key: str) -> None:
        from zendriver import cdp
        from zendriver.core.keys import KeyEvents, KeyPressEvent, SpecialKeys

        for event in KeyEvents(SpecialKeys[key.upper()]).to_cdp_events(KeyPressEvent.DOWN_AND_UP):
            self.page.run(self.page.tab.send(cdp.input_.dispatch_key_event(**event)))


class Page:
    def __init__(self, loop: asyncio.AbstractEventLoop, tab):
        self.loop, self.tab, self.keyboard = loop, tab, Keyboard(self)

    def run(self, coroutine):
        return self.loop.run_until_complete(coroutine)

    def evaluate(self, expression: str):
        return self.run(self.tab.evaluate(expression))

    @property
    def url(self) -> str:
        return self.evaluate("location.href") or ""

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: float = 45_000) -> None:
        self.run(asyncio.wait_for(self.tab.get(url), timeout / 1000))

    def locator(self, selector: str) -> Locator:
        return Locator(self, [selector])

    @contextmanager
    def expect_response(self, pattern, timeout: float = 30_000):
        # Playwright searches the URL; Zendriver full-matches it.
        pattern = re.compile(f".*(?:{pattern.pattern}).*", pattern.flags)

        async def enter():  # its futures must belong to this loop, so build it inside the loop
            return await self.tab.expect_response(pattern).__aenter__()

        expectation, box = self.run(enter()), Expectation()
        try:
            yield box
            body, encoded = self.run(asyncio.wait_for(expectation.response_body, timeout / 1000))
            box.value = Response("" if encoded else body)
        finally:
            self.run(expectation.__aexit__(None, None, None))


@contextmanager
def open_page(profile: Path, args: list[str], cdp_url: str | None = None):
    """Yield a Page: a new Chrome on `profile`, or a new tab in the always-on browser at `cdp_url`."""
    import zendriver as zd

    loop = asyncio.new_event_loop()
    browser = tab = None
    try:
        if cdp_url:
            parts = urlsplit(cdp_url)
            browser = loop.run_until_complete(zd.start(host=parts.hostname, port=parts.port))
            tab = loop.run_until_complete(browser.get("about:blank", new_tab=True))
        else:
            # Zendriver's defaults allow any web origin on the debugging port; its own client sends
            # no Origin header, so narrow it (the last copy of a Chrome switch wins).
            browser = loop.run_until_complete(zd.start(
                user_data_dir=str(profile), headless=False, browser="chrome",
                browser_args=[*args, "--remote-allow-origins=http://127.0.0.1"]))
            tab = browser.main_tab
        yield Page(loop, tab)
    finally:
        if browser is not None:
            if cdp_url:
                # Close only our tab, then drop the connection first so Zendriver's
                # exit cleanup cannot send Browser.close to the always-on browser.
                if tab is not None:
                    try:
                        loop.run_until_complete(tab.close())
                    except Exception:
                        pass
                loop.run_until_complete(browser.connection.aclose())
            else:
                loop.run_until_complete(browser.stop())
        loop.close()

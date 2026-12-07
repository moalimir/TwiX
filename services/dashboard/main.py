"""twix-dashboard: local desktop control surface beside the Telegram bot.

Same powers as the bot: review, controls, content and media submission, warm-up
responses, reconciliation, health. It also covers the routine CLI steps: settings
(written to config/settings.local.yaml), private reply previews, browser profile checks, and
one-shot discovery or audit runs. It writes queue and state rows
through the operator's own functions and never invokes the executor; the
scheduler stays the only dispatcher. This module is the HTTP layer; read models
live in read.py and mutations in actions.py.

Run:  python -m services.dashboard.main [--port 8787] [--open] [--new-token]

Bound to 127.0.0.1. Every API call needs the access token (kept in
data/dashboard_token, mode 0600) as the X-TwiX-Token header, plus a loopback Host
header that guards against DNS rebinding.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import secrets
import sys
import webbrowser
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from services.common.config import ROOT, settings
from services.common.db import DB_PATH, connect
from services.common.transport import describe
from services.dashboard import actions, jobs, read, relay
from services.dashboard.read import ApiError, Raw
from services.operator import assistant, health

log = logging.getLogger("twix.dashboard")
STATIC = Path(__file__).with_name("static")
TOKEN_FILE = ROOT / "data" / "dashboard_token"
FILES = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
         "/favicon.svg": ("favicon.svg", "image/svg+xml"),
         **{f"/js/{p.name}": (f"js/{p.name}", "text/javascript") for p in (STATIC / "js").glob("*.js")}}
CSP = ("default-src 'self'; img-src 'self' data: blob:; connect-src 'self'; style-src 'self'; "
       "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
MAX_BODY = 16_384
QUEUE_ITEM = re.compile(r"^/api/queue/(\d{1,18})$")
QUEUE_MEDIA = re.compile(r"^/api/queue/(\d{1,18})/media/(\d{1,2})$")
QUEUE_ACTION = re.compile(r"^/api/queue/(\d{1,18})/(approve|hold|drop|edit)$")
JOB = re.compile(r"^/api/jobs/([a-z_]{1,20})(/stop)?$")
PLAN_ACTION = re.compile(r"^/api/assistant/(\d{1,18})/(confirm|cancel)$")
MAX_MEDIA_BODY = actions.MAX_IMAGE * 4 // 3 + 4096


def route(con, server, method: str, url: str, body: dict):
    cfg = server.cfg
    now = datetime.now(timezone.utc)
    parts = urlsplit(url)
    path, query = parts.path, parse_qs(parts.query)
    if method == "GET":
        if path == "/api/overview":
            return read.overview(con, cfg, now)
        if path == "/api/queue":
            return read.queue(con, cfg, now, "recent" if query.get("scope") == ["recent"] else "open")
        if m := QUEUE_ITEM.match(path):
            return read.queue_item(con, cfg, now, int(m[1]))
        if m := QUEUE_MEDIA.match(path):
            return read.queue_media(con, int(m[1]), int(m[2]))
        if path == "/api/activity":
            return read.activity(con)
        if path == "/api/reports":
            return read.reports(con, cfg, now)
        if path == "/api/health":
            return health.check(con, cfg, now)
        if path == "/api/settings":
            return actions.settings_view()
        if path == "/api/jobs":
            return jobs.all_status()
        if path == "/api/setup":  # fresh settings: a sign-in job may have saved the primary handle
            return read.setup(con, settings(), now)
        if path == "/api/assistant":
            return {"enabled": cfg.get("assistant", {}).get("enabled") is True, "plans": assistant.recent(con)}
    elif method == "POST":
        if m := QUEUE_ACTION.match(path):
            return actions.queue_action(con, int(m[1]), m[2], body)
        if path.startswith("/api/control/"):
            return actions.control(con, cfg, path.removeprefix("/api/control/"), body)
        if path.startswith("/api/compose/"):
            return actions.compose(con, cfg, path.removeprefix("/api/compose/"), body)
        if path == "/api/settings":
            result = actions.save_settings(body)
            server.cfg = settings()
            return result
        if path == "/api/private_reply":
            return actions.private_reply(cfg, body)
        if path == "/api/browser/claim":  # the extension asks for a scheduler-created job
            return relay.claim(con, cfg, body)
        if path == "/api/browser/result":
            return relay.result(con, body)
        if m := JOB.match(path):
            return actions.job(m[1], bool(m[2]))
        if path == "/api/assistant":
            return actions.ask(con, cfg, body)
        if m := PLAN_ACTION.match(path):
            return actions.plan_action(con, cfg, int(m[1]), m[2])
    raise ApiError(404, "Not found")


class Handler(BaseHTTPRequestHandler):
    server_version = "TwiX"
    token: str = ""
    db_path: Path = DB_PATH

    def log_message(self, fmt, *args):  # keep tokens and bodies out of logs
        log.debug("%s %s", self.command, self.path.split("?")[0])

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8" if ctype.startswith(("text/", "application/json"))
                         else ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", CSP)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data) -> None:
        self._send(status, json.dumps(data, default=str).encode(), "application/json")

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _authed(self) -> bool:
        return hmac.compare_digest(self.headers.get("X-TwiX-Token", "").encode(), self.token.encode())

    def do_GET(self):
        if not self._host_ok():
            return self._json(403, {"error": "Forbidden host"})
        path = urlsplit(self.path).path
        if path in FILES:
            name, ctype = FILES[path]
            return self._send(200, (STATIC / name).read_bytes(), ctype)
        self._api("GET", {})

    def do_POST(self):
        if not self._host_ok():
            return self._json(403, {"error": "Forbidden host"})
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self._json(415, {"error": "JSON only"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._json(400, {"error": "Invalid length"})
        limit = MAX_MEDIA_BODY if urlsplit(self.path).path == "/api/compose/media" else MAX_BODY
        if not 0 <= length <= limit:
            return self._json(413, {"error": "Body too large"})
        if not self._authed():  # check before reading a large body
            return self._json(401, {"error": "Missing or invalid token. Open the URL printed at startup."})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"error": "Invalid JSON"})
        self._api("POST", body)

    def _api(self, method: str, body: dict) -> None:
        if not urlsplit(self.path).path.startswith("/api/"):
            return self._json(404, {"error": "Not found"})
        if not self._authed():
            return self._json(401, {"error": "Missing or invalid token. Open the URL printed at startup."})
        try:
            with closing(connect(self.db_path)) as con:
                result = route(con, self.server, method, self.path, body)
        except ApiError as exc:
            return self._json(exc.status, {"error": str(exc)})
        except Exception as exc:
            log.warning("Dashboard request failed (%s %s, %s)", method, urlsplit(self.path).path, describe(exc))
            return self._json(500, {"error": f"Request failed ({type(exc).__name__}). Check the dashboard log."})
        if isinstance(result, Raw):
            return self._send(200, result.body, result.ctype)
        self._json(200, result)


def load_token(path: Path = TOKEN_FILE, rotate: bool = False) -> str:
    """Reuse the stored token so restarts keep open tabs signed in; rotate on request."""
    if not rotate:
        try:
            token = path.read_text().strip()
            if len(token) >= 32:
                return token
        except OSError:
            pass
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    os.chmod(path, 0o600)
    return token


def make_server(port: int, token: str, cfg: dict, db_path: Path = DB_PATH) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"token": token, "db_path": db_path})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.cfg = cfg  # replaced when the operator saves settings
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("pydoll").setLevel(logging.WARNING)  # per-call CDP chatter
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--open", action="store_true", help="open the dashboard in the default browser")
    ap.add_argument("--new-token", action="store_true", help="rotate the access token (signs out open tabs)")
    args = ap.parse_args()
    token = load_token(rotate=args.new_token)
    server = make_server(args.port, token, settings())
    url = f"http://127.0.0.1:{args.port}/#token={token}"
    # Under systemd or launchd stdout lands in a log file, so print the token only to a terminal.
    print(f"TwiX dashboard: {url}" if sys.stdout.isatty() else
          f"TwiX dashboard: http://127.0.0.1:{args.port} (token in {TOKEN_FILE.relative_to(ROOT)})", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

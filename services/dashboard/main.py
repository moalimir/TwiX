"""twix-dashboard: local desktop control surface beside the Telegram bot.

Same powers as the bot: review, controls, content and media submission, warm-up
responses, reconciliation, health. It also covers the routine CLI steps: settings
(written to config/settings.local.yaml), private reply previews, the discovery
session, and one-shot discovery or audit runs. It writes queue and state rows
through the operator's own functions and never invokes the executor; the
scheduler stays the only dispatcher.

Run:  python -m services.dashboard.main [--port 8787] [--open] [--new-token]

Bound to 127.0.0.1. Every API call needs the access token (kept in
data/dashboard_token, mode 0600) as the X-TwiX-Token header, plus a loopback Host
header that guards against DNS rebinding.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import webbrowser
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlsplit

from services.auditor import learn
from services.common import config
from services.common.config import ROOT, settings
from services.common.db import DB_PATH, audit_healthy, connect
from services.dashboard import editable, jobs
from services.intelligence import gate, grounding, llm, response
from services.operator import assistant, bot, health, media, queue_ops, review, scheduler, stats
from services.operator.executor import live_enabled
from services.operator.queue_ops import parse_queue_time
from services.operator.scheduler import LEDGER_FMT
from services.operator.timing import effective_mode
from services.worker import ingest
from services.worker.ingest import target_follower_band

log = logging.getLogger("twix.dashboard")
STATIC = Path(__file__).with_name("static")
TOKEN_FILE = ROOT / "data" / "dashboard_token"
FILES = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
         "/app.js": ("app.js", "text/javascript"), "/favicon.svg": ("favicon.svg", "image/svg+xml")}
CSP = ("default-src 'self'; img-src 'self' data: blob:; connect-src 'self'; style-src 'self'; "
       "script-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
MAX_BODY = 16_384
MAX_IMAGE = 5 * 1024 * 1024        # X's still-image upload limit
MAX_MEDIA_BODY = MAX_IMAGE * 4 // 3 + 4096
IMAGE_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}
QUEUE_ITEM = re.compile(r"^/api/queue/(\d{1,18})$")
QUEUE_MEDIA = re.compile(r"^/api/queue/(\d{1,18})/media/(\d{1,2})$")
QUEUE_ACTION = re.compile(r"^/api/queue/(\d{1,18})/(approve|hold|drop|edit)$")
JOB = re.compile(r"^/api/jobs/([a-z_]{1,20})(/stop)?$")
PLAN_ACTION = re.compile(r"^/api/assistant/(\d{1,18})/(confirm|cancel)$")
COOKIE = re.compile(r"^[A-Za-z0-9%]{16,512}$")
OPEN = review.OPEN
APPROVED = ("APPROVED", "EXECUTING", "EXECUTION_UNKNOWN", "DRY_RUN", "EXECUTED", "FAILED")
draft_lock = threading.Lock()


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Raw:
    body: bytes
    ctype: str


# ---- read models -------------------------------------------------------------

def _rows(con, sql: str, args=()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def _since(now: datetime, days: int) -> str:
    return (now - timedelta(days=days)).strftime(LEDGER_FMT)


def _expiring(con, now: datetime, minutes: int = 30) -> int:
    soon = 0
    for (expiry,) in con.execute(f"SELECT expires_at FROM action_queue WHERE expires_at IS NOT NULL "
                                 f"AND status IN ({','.join('?' * len(OPEN))})", OPEN):
        try:
            soon += now < parse_queue_time(expiry) <= now + timedelta(minutes=minutes)
        except ValueError:
            continue
    return soon


def overview(con, cfg: dict, now: datetime) -> dict:
    state = dict(con.execute("SELECT * FROM system_state WHERE id=1").fetchone())
    mode = effective_mode(con, now, cfg)
    budget = cfg["budgets"]["away" if mode == "AWAY" else "active"]
    # Real ledger usage; the PAUSED mode already says nothing will dispatch.
    caps = scheduler.remaining_caps(con, now, cfg, mode)
    last_audit = con.execute(
        """SELECT kind, result, sampled_at FROM audit_log WHERE kind IN ('visibility','reach','audit_error','outcome')
           ORDER BY sampled_at DESC, id DESC LIMIT 1""").fetchone()
    notices = []
    followers = state["primary_follower_count"]
    if cfg.get("discovery", {}).get("primary_handle"):
        if followers is None:
            notices.append("Routine targeting awaits the first primary follower count.")
        elif target_follower_band(cfg, followers) is None:
            notices.append(f"Last sample · {followers} followers. The relative target range falls outside the "
                           "configured follower limits. Use watched accounts for curated quotes or a sourced original.")
    else:
        notices.append("discovery.primary_handle is unset, so reply targets use the absolute follower band.")
    if not cfg.get("discovery", {}).get("list_id"):
        notices.append("discovery.list_id is unset, so discovery uses search terms only.")
    if overlap := health.identity_overlap(cfg):
        notices.append(overlap)
    return {
        "now": now.isoformat(),
        "mode": mode,
        "stored_mode": state["mode"],
        "breaker_reason": state["breaker_reason"],
        "auto_release": bool(state["auto_release_enabled"]),
        "live": live_enabled(cfg),
        "dry_run": cfg.get("execution", {}).get("dry_run", True),
        "auditor_fresh": audit_healthy(con, now),
        "last_human": state["last_human_interaction_at"],
        "next_dispatch_at": state["next_dispatch_at"],
        "primary_followers": followers,
        "primary_sampled_at": state["primary_follower_sampled_at"],
        "caps": [{"name": k.removesuffix("_per_day"), "remaining": v, "budget": budget.get(k, 0)}
                 for k, v in caps.items()],
        "queue": dict(con.execute("SELECT status, COUNT(*) FROM action_queue GROUP BY status").fetchall()),
        "expiring_soon": _expiring(con, now),
        "unresolved": [r["id"] for r in _rows(
            con, "SELECT id FROM action_queue WHERE status IN ('EXECUTING','EXECUTION_UNKNOWN') ORDER BY id")],
        "evergreen": {"buffer": con.execute(
            """SELECT COUNT(*) FROM action_queue WHERE action_type='post' AND source='manual'
               AND status='APPROVED' AND scheduled_for IS NULL""").fetchone()[0],
            "target": cfg.get("content", {}).get("evergreen_buffer_min", 5)},
        "discovery": {
            "posts_24h": con.execute("SELECT COUNT(*) FROM discovered_posts WHERE ingested_at >= ?",
                                     (_since(now, 1),)).fetchone()[0],
            "last_ingest": con.execute("SELECT MAX(ingested_at) FROM discovered_posts").fetchone()[0],
        },
        "last_audit": dict(last_audit) if last_audit else None,
        "breakers": _rows(con, "SELECT result, sampled_at FROM audit_log WHERE kind='breaker' "
                               "ORDER BY id DESC LIMIT 5"),
        "notices": notices,
        "stats": stats.compute(con, now),
        "llm": {k: cfg.get("llm", {}).get(k) for k in ("provider", "model", "embedding_model",
                                                         "private_replies_hosted")},
    }


QUEUE_SQL = """SELECT q.*, p.author_handle AS src_author, p.author_follower_count AS src_followers,
                      p.author_bio AS src_bio, p.text AS src_text, p.posted_at AS src_posted_at,
                      p.top_replies AS src_replies
               FROM action_queue q LEFT JOIN discovered_posts p ON p.tweet_id = q.target_tweet_id"""


def _card(row: dict, cfg: dict, now: datetime, runtime) -> dict:
    card = review.card_text(row, cfg, now, runtime)
    row["details"] = card.split("\n\n", 1)[0].split("\n")[1:]
    row["revision"] = queue_ops.draft_revision(row["content"], row["media_paths"])
    row["can_approve"] = row["status"] in ("PENDING_REVIEW", "HELD") and row["action_type"] != "thread"
    try:
        row["media_count"] = len(json.loads(row["media_paths"])) if row["media_paths"] else 0
        row["src_replies"] = json.loads(row["src_replies"]) if row["src_replies"] else []
    except (ValueError, TypeError):
        row["media_count"], row["src_replies"] = 0, []
    return row


def queue(con, cfg: dict, now: datetime, scope: str) -> list[dict]:
    if scope == "open":
        sql, args = QUEUE_SQL + f" WHERE q.status IN ({','.join('?' * len(OPEN))}) ORDER BY q.id", OPEN
    else:
        sql, args = QUEUE_SQL + " ORDER BY q.id DESC LIMIT 150", ()
    runtime = review._runtime(con, cfg, now)
    return [_card(row, cfg, now, runtime) for row in _rows(con, sql, args)]


def queue_item(con, cfg: dict, now: datetime, qid: int) -> dict:
    rows = _rows(con, QUEUE_SQL + " WHERE q.id=?", (qid,))
    if not rows:
        raise ApiError(404, f"Queue item #{qid} not found")
    return _card(rows[0], cfg, now, review._runtime(con, cfg, now))


def queue_media(con, qid: int, index: int) -> Raw:
    row = con.execute("SELECT media_paths, action_type, content FROM action_queue WHERE id=?", (qid,)).fetchone()
    try:
        paths = media.post_paths(row["media_paths"], row["action_type"], row["content"]) if row else []
    except ValueError:
        paths = []
    if index >= len(paths):
        raise ApiError(404, "Attachment unavailable")
    path = Path(paths[index])
    return Raw(path.read_bytes(), IMAGE_TYPES.get(path.suffix, "application/octet-stream"))


def _replies(rows: list[dict]) -> list[dict]:
    for row in rows:
        try:
            row["top_replies"] = json.loads(row["top_replies"]) if row.get("top_replies") else []
        except (ValueError, TypeError):
            row["top_replies"] = []
    return rows


def activity(con) -> dict:
    return {
        "decided": _rows(con, """SELECT id, action_type, status, source, autonomy_tier, content, target_tweet_id,
                                 target_user_id, executed_tweet_id, strategy, critic_score, algo_score, linter_flags,
                                 injection_flag, scheduled_for, expires_at, created_at FROM action_queue
                                 WHERE status NOT IN ('PENDING_REVIEW','HELD','AUTO_RELEASED')
                                 ORDER BY id DESC LIMIT 60"""),
        "ledger": _rows(con, "SELECT * FROM execution_ledger ORDER BY id DESC LIMIT 60"),
        "audit": _rows(con, "SELECT id, kind, tweet_id, result, sampled_at FROM audit_log ORDER BY id DESC LIMIT 80"),
        "discovered": _replies(_rows(con, """SELECT tweet_id, author_handle, author_follower_count, author_bio, text,
                                             velocity, posted_at, ingested_at, top_replies FROM discovered_posts
                                             ORDER BY ingested_at DESC LIMIT 100""")),
        "outcomes": _rows(con, """SELECT o.executed_tweet_id, COALESCE(o.action_type, q.action_type) AS action_type,
                                  o.sample_stage, o.likes, o.replies, o.reposts, o.profile_visits, o.sampled_at,
                                  q.content FROM outcomes o
                                  LEFT JOIN action_queue q ON q.executed_tweet_id = o.executed_tweet_id
                                  ORDER BY o.id DESC LIMIT 60"""),
        "candidates": _rows(con, """SELECT user_id, handle, follower_count, ff_ratio, fit_score, reciprocity_signal,
                                    warmup_status, followed_at, followed_back, last_posted_at FROM candidates
                                    ORDER BY fit_score DESC NULLS LAST LIMIT 60"""),
    }


def _bucket(status: str) -> str:
    if status in OPEN:
        return "open"
    if status in APPROVED:
        return "approved"
    return {"REJECTED": "dropped", "EXPIRED": "expired"}.get(status, "other")


def _funnel(con, key: str, since: str) -> list[dict]:
    assert key in ("source", "action_type")
    groups: dict[str, dict] = {}
    for name, status, n in con.execute(
            f"SELECT {key}, status, COUNT(*) FROM action_queue WHERE autonomy_tier>1 AND created_at>=? GROUP BY 1,2",
            (since,)):
        g = groups.setdefault(name, {"name": name, "open": 0, "approved": 0, "dropped": 0, "expired": 0, "other": 0})
        g[_bucket(status)] += n
    for g in groups.values():
        decided = g["approved"] + g["dropped"] + g["expired"]
        g["total"] = decided + g["open"] + g["other"]
        g["acceptance_pct"] = round(100 * g["approved"] / decided, 1) if decided else None
    return sorted(groups.values(), key=lambda g: -g["total"])


def _flag_counts(values) -> list[dict]:
    counts: dict[str, int] = {}
    for raw in values:
        try:
            items = json.loads(raw) if raw else []
        except ValueError:
            items = [raw]
        stack = list(items) if isinstance(items, list) else [items]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                stack.extend(item.get("flags", []))
            elif item:
                counts[str(item)] = counts.get(str(item), 0) + 1
    return [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])][:12]


def reports(con, cfg: dict, now: datetime, days: int = 14) -> dict:
    dates = [(now.date() - timedelta(days=i)).isoformat() for i in reversed(range(days))]
    start = dates[0]
    series_sql = {
        "discovered": "SELECT date(ingested_at), COUNT(*) FROM discovered_posts WHERE date(ingested_at)>=? GROUP BY 1",
        "drafted": "SELECT date(created_at), COUNT(*) FROM action_queue WHERE content IS NOT NULL "
                   "AND autonomy_tier>1 AND date(created_at)>=? GROUP BY 1",
        "dry_runs": "SELECT date(sampled_at), COUNT(*) FROM audit_log WHERE kind='dry_run' AND date(sampled_at)>=? GROUP BY 1",
        "executed": "SELECT date(executed_at), COUNT(*) FROM execution_ledger WHERE date(executed_at)>=? GROUP BY 1",
    }
    daily = {}
    for name, sql in series_sql.items():
        counts = dict(con.execute(sql, (start,)).fetchall())
        daily[name] = [{"date": d, "value": counts.get(d, 0)} for d in dates]

    month = _since(now, 30)
    quality = dict(con.execute(
        """SELECT COUNT(*) AS drafts, AVG(critic_score) AS critic_avg, AVG(algo_score) AS rank_avg,
                  COALESCE(SUM(injection_flag),0) AS injection_flags,
                  COALESCE(SUM(linter_flags IS NOT NULL AND linter_flags NOT IN ('[]','')),0) AS linted
           FROM action_queue WHERE content IS NOT NULL AND autonomy_tier>1 AND created_at>=?""", (month,)).fetchone())
    try:
        policy = learn.growth_policy(con, cfg)
    except ValueError:
        policy = None
    measured = sorted(learn._measured_content(con), key=lambda r: r[2], reverse=True)
    return {
        "days": days,
        "daily": daily,
        "lanes": _funnel(con, "source", month),
        "types": _funnel(con, "action_type", month),
        "quality": quality,
        "lint_flags": _flag_counts(v for (v,) in con.execute(
            "SELECT linter_flags FROM action_queue WHERE created_at>=? AND linter_flags IS NOT NULL", (month,))),
        "gate_failures": _flag_counts(v for (v,) in con.execute(
            "SELECT result FROM audit_log WHERE kind IN ('gate_rejection','gate_injection') AND sampled_at>=?",
            (month,))),
        "gate_decisions": _rows(con, "SELECT result AS name, COUNT(*) AS count FROM audit_log WHERE kind='gate' "
                                     "AND sampled_at>=? GROUP BY 1 ORDER BY 2 DESC", (month,)),
        "breakers": _rows(con, "SELECT result AS name, COUNT(*) AS count, MAX(sampled_at) AS last FROM audit_log "
                               "WHERE kind='breaker' AND sampled_at>=? GROUP BY 1 ORDER BY 2 DESC", (month,)),
        "strategies": {
            "engagement": learn.strategy_scores(con),
            "usage": dict(con.execute("SELECT strategy, COUNT(*) FROM action_queue WHERE strategy IS NOT NULL "
                                      "AND created_at>=? GROUP BY 1", (month,)).fetchall()),
            "bandit_enabled": bool(cfg.get("growth", {}).get("bandit_enabled")),
            "policy": None if policy is None else {"reply_share": policy.reply_share,
                                                   "max_age_minutes": policy.max_age_minutes},
        },
        "top": [{"action_type": a, "content": c, "engagement": e, "minutes_after_source": m}
                for a, c, e, m in measured[:8] if e > 0],
        "audience": dict(con.execute(
            """SELECT COUNT(*) AS candidates, COALESCE(SUM(warmup_status NOT IN ('none','')),0) AS warmed,
                      COALESCE(SUM(followed_at IS NOT NULL),0) AS followed,
                      COALESCE(SUM(followed_back=1),0) AS followed_back, AVG(fit_score) AS fit_avg
               FROM candidates""").fetchone()),
        "followers": _rows(con, "SELECT sampled_at, follower_count FROM follower_snapshots "
                                "ORDER BY sampled_at DESC LIMIT 90")[::-1],
    }


# ---- mutations ---------------------------------------------------------------

def _text(body: dict, key: str, limit: int = 4000) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ApiError(400, f"'{key}' must be non-empty text up to {limit} characters")
    return value.strip()


def _x_id(body: dict, key: str) -> str:
    value = bot._x_id(_text(body, key, 20))
    if value is None:
        raise ApiError(400, f"'{key}' must be a numeric X ID")
    return value


def queue_action(con, qid: int, action: str, body: dict) -> dict:
    queue_ops.touch_human(con)
    if action == "approve":
        revision = body.get("revision")
        ok = isinstance(revision, str) and queue_ops.approve(con, qid, revision=revision)
    elif action == "edit":
        ok = queue_ops.edit(con, qid, _text(body, "text"))
    else:
        ok = {"hold": queue_ops.hold, "drop": queue_ops.drop}[action](con, qid)
    if not ok:
        raise ApiError(409, f"#{qid} unchanged. It may have changed, expired, or failed its source check.")
    log.info("dashboard %s #%s", action, qid)
    return {"message": {"approve": f"Approved #{qid}", "edit": f"Saved #{qid}. It now requires approval.",
                        "hold": f"Held #{qid}", "drop": f"Dropped #{qid}"}[action]}


def control(con, cfg: dict, action: str, body: dict) -> dict:
    log.info("dashboard control %s", action)
    if action == "pause":
        scheduler.trip(con, "manual_pause", only_if_running=True)
        queue_ops.touch_human(con)
        return {"message": "PAUSED"}
    if action == "killswitch":
        return {"message": bot.killswitch(con)}
    queue_ops.touch_human(con)
    if action == "resume":
        return {"message": bot.resume(con, cfg)}
    if action == "mode":
        mode = str(body.get("mode", "")).upper()
        if mode not in ("ACTIVE", "AWAY") or not queue_ops.set_mode(con, mode):
            raise ApiError(409, "Mode unchanged. Resume a paused system or resolve the uncertain action first.")
        return {"message": f"Mode {mode}"}
    if action == "reconcile":
        qid, outcome, tweet_id = body.get("id"), body.get("outcome"), body.get("tweet_id") or None
        if type(qid) is not int or not 0 < qid < 2**63 or outcome not in ("sent", "unsent"):
            raise ApiError(400, "Give a queue item ID and outcome sent or unsent")
        if tweet_id is not None and (outcome != "sent" or bot._x_id(str(tweet_id)) is None):
            raise ApiError(400, "A posted ID is numeric and only applies to sent")
        try:
            ok = scheduler.reconcile(con, qid, outcome, tweet_id)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        if not ok:
            raise ApiError(409, f"#{qid} is not awaiting reconciliation")
        return {"message": f"#{qid} recorded as {outcome}. Resume when ready."}
    raise ApiError(404, "Unknown control")


def _image_suffix(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _save_image(body: dict) -> Path:
    raw = body.get("data")
    try:
        data = base64.b64decode(raw, validate=True) if isinstance(raw, str) else b""
    except (binascii.Error, ValueError):
        data = b""
    if not data:
        raise ApiError(400, "Attach an image")
    if len(data) > MAX_IMAGE:
        raise ApiError(413, "Images are limited to 5 MB")
    suffix = _image_suffix(data)
    if suffix is None:
        raise ApiError(415, "Use a JPEG, PNG, GIF, or WebP image")
    # Content-addressed name: re-uploading the same image reuses its queue item, like a Telegram retry.
    path = media.MEDIA_DIR / f"desktop-{hashlib.sha256(data).hexdigest()[:32]}{suffix}"
    if gate.lint_media_post(body.get("caption"), [str(path)]):
        raise ApiError(400, "Use a caption with 1–280 characters and no links")
    if not media.local_directory():
        raise ApiError(500, "Unsafe media directory")
    media.MEDIA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not media.file_ready(path):
        with NamedTemporaryFile(dir=media.MEDIA_DIR, prefix=".upload-") as staged:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
            try:
                os.link(staged.name, path)
            except FileExistsError:
                if not media.file_ready(path):
                    raise
    return path


def compose(con, cfg: dict, kind: str, body: dict) -> dict:
    queue_ops.touch_human(con)
    log.info("dashboard compose %s", kind)
    if kind == "post":
        try:
            qid = queue_ops.enqueue_manual(con, _text(body, "text"), scheduled_for=body.get("scheduled_for") or None)
        except ValueError:
            raise ApiError(400, "Use an ISO time with a UTC offset, for example 2026-12-01T14:00:00Z") from None
        return {"message": f"Queued original #{qid} for review", "id": qid}
    if kind == "media":
        path = _save_image(body)
        try:
            qid = queue_ops.enqueue_manual(con, body["caption"], media_paths=[str(path)])
        except ValueError:
            raise ApiError(400, "Image unavailable. Upload it again.") from None
        return {"message": f"Queued media post #{qid} for review", "id": qid}
    if kind in ("like", "bookmark"):
        target = _x_id(body, "target")
        with con:
            qid = queue_ops.enqueue_reaction(con, kind, target, queue_ops.known_author(con, target))
        if not qid:
            raise ApiError(409, "That action already exists for this post")
        return {"message": f"Queued Tier 1 {kind} #{qid}"}
    if kind in ("follow", "unfollow"):
        qid = queue_ops.enqueue_relationship(con, kind, _x_id(body, "target"))
        if not qid:
            raise ApiError(409, "Ineligible or already queued")
        return {"message": f"Queued {kind} #{qid} for review", "id": qid}
    if kind == "response":
        user_id, evidence = _x_id(body, "user_id"), _x_id(body, "evidence_id")
        if body.get("response_kind") not in ("like", "reply"):
            raise ApiError(400, "Response kind must be like or reply")
        if not queue_ops.record_response(con, user_id, body["response_kind"], evidence):
            raise ApiError(409, "No eligible warm-up, or the response is already recorded")
        return {"message": "Warm-up response recorded"}
    # Model-backed drafts: one at a time, outside any SQLite transaction.
    if kind not in ("draft", "draft_public", "reply_help"):
        raise ApiError(404, "Unknown compose kind")
    if kind == "reply_help" and cfg.get("content", {}).get("reply_help_enabled") is not True:
        raise ApiError(403, "Public reply help is disabled (content.reply_help_enabled)")
    if not draft_lock.acquire(blocking=False):
        raise ApiError(429, "Another draft is still running")
    try:
        if kind == "draft":
            qid = gate.process_seed(con, _text(body, "topic", 500), cfg)
        elif kind == "draft_public":
            url, excerpt = _text(body, "url", 500), _text(body, "excerpt", 3500)
            if not grounding.valid_source(url, excerpt):
                raise ApiError(400, "Use an HTTPS source URL and a public excerpt up to 3500 characters")
            qid = gate.process_sourced_post(con, url, excerpt, cfg)
        else:
            qid = gate.process_reply_help(con, _x_id(body, "tweet_id"), cfg)
    finally:
        draft_lock.release()
    if qid is None:
        raise ApiError(422, "No draft passed the quality gate")
    return {"message": f"Queued draft #{qid} for review", "id": qid}


def settings_view() -> dict:
    path = config.LOCAL_PATH
    return {**editable.describe(settings(), config.base_settings(), config.local_overrides()),
            "file": str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)}


def save_settings(body: dict) -> dict:
    updates, resets = body.get("set", {}), body.get("reset", [])
    if not isinstance(updates, dict) or not isinstance(resets, list) or not all(isinstance(r, str) for r in resets):
        raise ApiError(400, "Send {set: {path: value}, reset: [path]}")
    unknown = [path for path in [*updates, *resets] if path not in editable.SPEC]
    if unknown:
        raise ApiError(400, f"Not editable from the dashboard: {', '.join(unknown[:3])}")
    data, errors = config.local_overrides(), []
    for path, value in updates.items():
        try:
            editable.put(data, path, editable.clean(path, value))
        except ValueError as exc:
            errors.append(f"{editable.LABELS[path]} {exc}")
    if errors:
        raise ApiError(400, "; ".join(errors[:4]))
    for path in resets:
        editable.drop(data, path)
    config.save_overrides(data)
    log.info("dashboard settings saved (%d set, %d reset)", len(updates), len(resets))
    return {"message": "Saved. Dashboard jobs use it now; restart the worker, operator and auditor to apply."}


def private_reply(cfg: dict, body: dict) -> dict:
    """Preview only: the excerpt and the reply never reach the queue, logs, or disk."""
    goal = _text(body, "goal", response.MAX_GOAL)
    excerpt = _text(body, "excerpt", response.MAX_EXCERPT)
    if not isinstance(body.get("hosted"), bool):
        raise ApiError(400, "'hosted' must be true or false")
    cfg = response.private_config(cfg, body["hosted"])
    if not draft_lock.acquire(blocking=False):
        raise ApiError(429, "Another draft is still running")
    try:
        result = response.draft(goal, {"parent": excerpt}, cfg)
    finally:
        draft_lock.release()
    if result is None:
        raise ApiError(422, "No valid response. Check the model on the Health page.")
    return {"decision": result.decision, "text": result.text, "rationale": result.rationale,
            "provider": llm.resolve_provider(cfg)}


def save_burner(body: dict) -> dict:
    """Store a discovery (read-only) session, like scripts/add_account.py. Values are never echoed or logged."""
    try:
        username = editable.handle(body.get("username"))
    except ValueError:
        raise ApiError(400, "Enter the burner's X handle") from None
    values = [body.get("auth_token"), body.get("ct0")]
    if not all(isinstance(v, str) and COOKIE.match(v.strip()) for v in values):
        raise ApiError(400, "Paste the auth_token and ct0 cookie values")
    from twscrape import API

    cookies = f"auth_token={values[0].strip()}; ct0={values[1].strip()}"
    ingest.ACCOUNTS_DB.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(API(str(ingest.ACCOUNTS_DB)).pool.add_account_cookies(username, cookies))
    os.chmod(ingest.ACCOUNTS_DB, 0o600)
    log.info("dashboard discovery session updated")
    return {"message": f"Saved the discovery session for @{username}. Run a discovery cycle to test it."}


def ask(con, cfg: dict, body: dict) -> dict:
    request = body.get("request")
    if not draft_lock.acquire(blocking=False):  # one model call at a time, like drafts
        raise ApiError(429, "Another model call is still running")
    try:
        return assistant.propose(con, cfg, request, "dashboard")
    except assistant.InputError as exc:
        raise ApiError(403 if "assistant.enabled" in str(exc) else 400, str(exc)) from None
    finally:
        draft_lock.release()


def plan_action(con, cfg: dict, plan_id: int, action: str) -> dict:
    try:
        if action == "cancel":
            return assistant.cancel(con, plan_id)
        drafts = any(s["command"] == "draft" for s in assistant.view(con, plan_id)["steps"])
        if drafts and not draft_lock.acquire(blocking=False):
            raise ApiError(429, "Another model call is still running")
        try:
            return assistant.confirm(con, cfg, plan_id)
        finally:
            if drafts:
                draft_lock.release()
    except assistant.Conflict as exc:
        raise ApiError(409, str(exc)) from None


def job(name: str, stop: bool) -> dict:
    if name not in jobs.COMMANDS:
        raise ApiError(404, "Unknown job")
    if stop:
        if not jobs.stop(name):
            raise ApiError(409, "That job is not running")
        return {"message": "Stopping"}
    try:
        jobs.start(name)
    except RuntimeError as exc:
        raise ApiError(409, str(exc)) from None
    log.info("dashboard job %s started", name)
    return {"message": f"Started: {jobs.COMMANDS[name][0]}"}


# ---- HTTP --------------------------------------------------------------------

def route(con, server, method: str, url: str, body: dict):
    cfg = server.cfg
    now = datetime.now(timezone.utc)
    parts = urlsplit(url)
    path, query = parts.path, parse_qs(parts.query)
    if method == "GET":
        if path == "/api/overview":
            return overview(con, cfg, now)
        if path == "/api/queue":
            return queue(con, cfg, now, "recent" if query.get("scope") == ["recent"] else "open")
        if m := QUEUE_ITEM.match(path):
            return queue_item(con, cfg, now, int(m[1]))
        if m := QUEUE_MEDIA.match(path):
            return queue_media(con, int(m[1]), int(m[2]))
        if path == "/api/activity":
            return activity(con)
        if path == "/api/reports":
            return reports(con, cfg, now)
        if path == "/api/health":
            return health.check(con, cfg, now)
        if path == "/api/settings":
            return settings_view()
        if path == "/api/jobs":
            return jobs.all_status()
        if path == "/api/assistant":
            return {"enabled": cfg.get("assistant", {}).get("enabled") is True, "plans": assistant.recent(con)}
    elif method == "POST":
        if m := QUEUE_ACTION.match(path):
            return queue_action(con, int(m[1]), m[2], body)
        if path.startswith("/api/control/"):
            return control(con, cfg, path.removeprefix("/api/control/"), body)
        if path.startswith("/api/compose/"):
            return compose(con, cfg, path.removeprefix("/api/compose/"), body)
        if path == "/api/settings":
            result = save_settings(body)
            server.cfg = settings()
            return result
        if path == "/api/private_reply":
            return private_reply(cfg, body)
        if path == "/api/burner":
            return save_burner(body)
        if m := JOB.match(path):
            return job(m[1], bool(m[2]))
        if path == "/api/assistant":
            return ask(con, cfg, body)
        if m := PLAN_ACTION.match(path):
            return plan_action(con, cfg, int(m[1]), m[2])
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
            log.warning("Dashboard request failed (%s %s, %s)", method, urlsplit(self.path).path, type(exc).__name__)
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
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--open", action="store_true", help="open the dashboard in the default browser")
    ap.add_argument("--new-token", action="store_true", help="rotate the access token (signs out open tabs)")
    args = ap.parse_args()
    token = load_token(rotate=args.new_token)
    server = make_server(args.port, token, settings())
    url = f"http://127.0.0.1:{args.port}/#token={token}"
    print(f"TwiX dashboard: {url}", flush=True)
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

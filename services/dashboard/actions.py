"""Dashboard mutations. They change queue and state rows through the operator's own
functions and never invoke the executor; the scheduler stays the only dispatcher."""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import logging
import os
import re
import threading
from pathlib import Path
from tempfile import NamedTemporaryFile

from services.common import config
from services.common.config import ROOT, settings
from services.dashboard import editable, jobs
from services.dashboard.read import ApiError
from services.intelligence import gate, grounding, llm, response
from services.operator import assistant, controls, media, queue_ops
from services.worker import ingest

log = logging.getLogger("twix.dashboard")
MAX_IMAGE = 5 * 1024 * 1024        # X's still-image upload limit
COOKIE = re.compile(r"^[A-Za-z0-9%]{16,512}$")
draft_lock = threading.Lock()


def _text(body: dict, key: str, limit: int = 4000) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ApiError(400, f"'{key}' must be non-empty text up to {limit} characters")
    return value.strip()


def _x_id(body: dict, key: str) -> str:
    value = controls.x_id(_text(body, key, 20))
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
        return {"message": controls.pause(con)}
    if action == "killswitch":
        return {"message": controls.killswitch(con)}
    queue_ops.touch_human(con)
    if action == "resume":
        return {"message": controls.resume(con, cfg)[1]}
    try:
        if action == "mode":
            ok, message = controls.set_mode(con, body.get("mode"))
        elif action == "reconcile":
            ok, message = controls.reconcile(con, body.get("id"), body.get("outcome"), body.get("tweet_id") or None)
        else:
            raise ApiError(404, "Unknown control")
    except ValueError as exc:
        raise ApiError(400, str(exc)) from None
    if not ok:
        raise ApiError(409, message)
    return {"message": message}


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
        raise ApiError(422, gate.NO_SEED_DRAFT if kind == "draft" else "No draft passed the quality gate")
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

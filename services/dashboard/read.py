"""Dashboard read models: plain dicts built from SQLite rows, for the JSON API."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from services.auditor import learn
from services.common.db import audit_healthy
from services.common.xpage import PRIMARY_STATUS
from services.operator import health, media, queue_ops, review, scheduler, stats
from services.operator.executor import live_enabled
from services.operator.queue_ops import OPEN, UNRESOLVED, marks, parse_queue_time
from services.operator.scheduler import LEDGER_FMT
from services.operator.timing import effective_mode
from services.worker.ingest import target_follower_band

log = logging.getLogger("twix.dashboard")
APPROVED = ("APPROVED", "EXECUTING", "EXECUTION_UNKNOWN", "DRY_RUN", "EXECUTED", "FAILED")
IMAGE_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Raw:
    body: bytes
    ctype: str


def _rows(con, sql: str, args=()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def _since(now: datetime, days: int) -> str:
    return (now - timedelta(days=days)).strftime(LEDGER_FMT)


def _expiring(con, now: datetime, minutes: int = 30) -> int:
    soon = 0
    for (expiry,) in con.execute(f"SELECT expires_at FROM action_queue WHERE expires_at IS NOT NULL "
                                 f"AND status IN ({marks(OPEN)})", OPEN):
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
            con, f"SELECT id FROM action_queue WHERE status IN ({marks(UNRESOLVED)}) ORDER BY id", UNRESOLVED)],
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
    row["can_approve"] = row["status"] in queue_ops.APPROVABLE and row["action_type"] != "thread"
    try:
        row["media_count"] = len(json.loads(row["media_paths"])) if row["media_paths"] else 0
        row["src_replies"] = json.loads(row["src_replies"]) if row["src_replies"] else []
    except (ValueError, TypeError):
        row["media_count"], row["src_replies"] = 0, []
    return row


def queue(con, cfg: dict, now: datetime, scope: str) -> list[dict]:
    if scope == "open":
        sql, args = QUEUE_SQL + f" WHERE q.status IN ({marks(OPEN)}) ORDER BY q.id", OPEN
    else:
        sql, args = QUEUE_SQL + " ORDER BY q.id DESC LIMIT 150", ()
    runtime = review.release_state(con, cfg, now)
    return [_card(row, cfg, now, runtime) for row in _rows(con, sql, args)]


def queue_item(con, cfg: dict, now: datetime, qid: int) -> dict:
    rows = _rows(con, QUEUE_SQL + " WHERE q.id=?", (qid,))
    if not rows:
        raise ApiError(404, f"Queue item #{qid} not found")
    return _card(rows[0], cfg, now, review.release_state(con, cfg, now))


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
        "decided": _rows(con, f"""SELECT id, action_type, status, source, autonomy_tier, content, target_tweet_id,
                                 target_user_id, executed_tweet_id, strategy, critic_score, algo_score, linter_flags,
                                 injection_flag, scheduled_for, expires_at, created_at FROM action_queue
                                 WHERE status NOT IN ({marks(OPEN)})
                                 ORDER BY id DESC LIMIT 60""", OPEN),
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
        "candidates": _rows(con, """SELECT user_id, handle, follower_count, ff_ratio, interest_score, mutual_ratio,
                                    found_via, fit_score, reciprocity_signal,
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
    measured = sorted(learn.measured_content(con), key=lambda r: r[2], reverse=True)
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


SERVICES = ["python -m services.worker.main", "python -m services.auditor.main --loop",
            "python -m services.operator.main", "python deploy/launchd/render.py ~/Library/LaunchAgents"]


def _primary_check(handle: str) -> dict:
    """The primary's last browser check (which X app, write-hook canary), if it was this handle."""
    try:
        seen = json.loads(PRIMARY_STATUS.read_text())
    except (OSError, ValueError):
        return {}
    return seen if handle and str(seen.get("handle", "")).lower() == handle.lower() else {}


def setup(con, cfg: dict, now: datetime) -> list[dict]:
    """The first-run checklist in order; `jobs` name the dashboard jobs that do a step. Opens no browser."""
    discovery = cfg.get("discovery", {})
    primary = (discovery.get("primary_handle") or "").strip("@ ")
    terms, list_id = discovery.get("search_terms") or [], discovery.get("list_id")
    telegram = bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))
    chat, burners = health._chat_probe(cfg), health._burner_probe()
    ingest = con.execute("SELECT MAX(ingested_at) FROM discovered_posts").fetchone()[0]
    seen = _primary_check(primary)
    checked = (f" · X's {seen['app']}, write hooks {seen['write_hooks']} (checked {health._age(seen.get('at'), now)})"
               if seen else "")
    return [
        {"title": "Connect the model gateway", "ok": chat["ok"], "detail": chat["detail"],
         "hint": "Scoring and drafting call the LLM set in Settings → Models (9Router by default). "
                 "Start it, then check again.", "settings": "Models"},
        {"title": "Sign in the primary account", "ok": bool(primary) and "missing" not in seen.get("write_hooks", ""),
         "detail": f"@{primary}{checked}" if primary else "Not signed in",
         "hint": "Opens a TwiX Chrome window. Sign in to the account TwiX posts as; its handle is saved "
                 "when the window closes. Check it any time.", "jobs": ["browser_login", "browser_check"]},
        {"title": "Sign in a discovery burner", "ok": burners["ok"], "detail": burners["detail"],
         "hint": "A separate, phone-verified account that only reads, never the primary.",
         "jobs": ["burner_login", "burner_check"]},
        {"title": "Choose what to discover", "ok": bool(terms or list_id),
         "detail": f"{len(terms)} search term{'' if len(terms) == 1 else 's'}" + (" and a list" if list_id else ""),
         "hint": "Search terms and an optional private X List, in Settings → Discovery.", "settings": "Discovery"},
        {"title": "Connect Telegram", "ok": True if telegram else None, "optional": True,
         "detail": "Configured" if telegram else "Not set: the dashboard works without it",
         "hint": "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env for review cards on your phone."},
        {"title": "Run a dry-run discovery", "ok": ingest is not None,
         "detail": f"Last discovery {health._age(ingest, now)}",
         "hint": "Reads through a burner and drafts replies for Review. Nothing is posted.", "jobs": ["discovery"]},
        {"title": "Start the services", "ok": None, "detail": health.live_probe(cfg, telegram)["detail"],
         "hint": "Run these from the project folder, or install them as login items with the last one. "
                 "Only the operator posts, and live writes stay off until you set execution.dry_run to false.",
         "commands": SERVICES},
    ]

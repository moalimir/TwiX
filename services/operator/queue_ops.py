"""Queue mutations behind the control bot: approve / edit / hold / drop, manual
content, mode switches. Deterministic db ops — testable without Telegram.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from hashlib import blake2s

from services.auditor.learn import strategy_for
from services.intelligence.grounding import cited_post
from services.operator.media import post_paths

APPROVABLE = ("PENDING_REVIEW", "HELD")
HOLDABLE = ("PENDING_REVIEW", "AUTO_RELEASED")
OPEN = (*APPROVABLE, "AUTO_RELEASED")
UNRESOLVED = ("EXECUTING", "EXECUTION_UNKNOWN")


def marks(statuses: tuple[str, ...]) -> str:
    """Placeholders for `status IN (...)`; pass the same tuple as parameters."""
    return ",".join("?" * len(statuses))


def parse_queue_time(value: str, *, require_offset: bool = False) -> datetime:
    """Read a queue timestamp as an aware UTC instant, including legacy UTC values."""
    if not isinstance(value, str) or ("T" not in value and " " not in value):
        raise ValueError("expected an ISO date and time")
    instant = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if instant.tzinfo is None:
        if require_offset:
            raise ValueError("schedule needs a UTC offset or Z")
        instant = instant.replace(tzinfo=timezone.utc)
    try:
        return instant.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("timestamp is outside the UTC date range") from exc


def touch_human(con: sqlite3.Connection) -> None:
    con.execute(
        """UPDATE system_state SET last_human_interaction_at=datetime('now'), updated_at=datetime('now'),
           mode=CASE WHEN mode='AWAY' AND away_automatic=1 THEN 'ACTIVE' ELSE mode END,
           away_automatic=0 WHERE id=1"""
    )
    con.commit()


def draft_revision(content: str | None, media_paths: str | None = None) -> str:
    revision = blake2s((content or "").encode(), digest_size=8)
    if media_paths is not None:
        revision.update(json.dumps([content, str(media_paths)]).encode())
    return revision.hexdigest()


def approve(con: sqlite3.Connection, qid: int, now: datetime | None = None, *, revision: str | None = None) -> bool:
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            f"""SELECT expires_at, scheduled_for, content, media_paths, action_type FROM action_queue
               WHERE id=? AND status IN ({marks(APPROVABLE)}) AND action_type!='thread'
                 AND (source!='curated' OR expires_at IS NOT NULL)""",
            (qid, *APPROVABLE),
        ).fetchone()
        if row is None:
            return False
        expiry, schedule, content, media_paths, action_type = row
        try:
            post_paths(media_paths, action_type, content)
            if revision is not None and draft_revision(content, media_paths) != revision:
                return False
            if expiry is not None and parse_queue_time(expiry) <= (now or datetime.now(timezone.utc)):
                return False
            if schedule is not None:
                parse_queue_time(schedule)
        except ValueError:
            return False
        con.execute("UPDATE action_queue SET status='APPROVED' WHERE id=?", (qid,))
    return True


def drop(con: sqlite3.Connection, qid: int) -> bool:
    cur = con.execute(
        f"UPDATE action_queue SET status='REJECTED' WHERE id=? AND status IN ({marks(OPEN)})",
        (qid, *OPEN),
    )
    con.commit()
    return cur.rowcount > 0


def hold(con: sqlite3.Connection, qid: int) -> bool:
    cur = con.execute(
        f"UPDATE action_queue SET status='HELD' WHERE id=? AND status IN ({marks(HOLDABLE)})", (qid, *HOLDABLE))
    con.commit()
    return cur.rowcount > 0


def edit(con: sqlite3.Connection, qid: int, text: str) -> bool:
    if not text.strip():
        return False
    row = con.execute("SELECT source_url, source_excerpt, media_paths, action_type FROM action_queue WHERE id=?",
                      (qid,)).fetchone()
    if row is None:
        return False
    source_url, excerpt, media_paths, action_type = row
    if source_url is not None:
        text = cited_post(text, source_url, excerpt)
        if text is None:
            return False
    try:
        post_paths(media_paths, action_type, text)
    except ValueError:
        return False
    cur = con.execute(
        f"""UPDATE action_queue SET content=?, autonomy_tier=3, auto_release_at=NULL, critic_score=NULL, algo_score=NULL,
           status=CASE WHEN status='AUTO_RELEASED' THEN 'PENDING_REVIEW' ELSE status END
           WHERE id=? AND content IS NOT NULL AND status IN ({marks(OPEN)})""",
        (text, qid, *OPEN),
    )
    con.commit()
    return cur.rowcount > 0


def enqueue_manual(con: sqlite3.Connection, text: str, action_type: str = "post",
                   scheduled_for: str | None = None, strategy: str | None = None, *,
                   media_paths: list[str] | None = None) -> int:
    """Queue an operator-submitted original (Tier 3, source=manual). Returns row id."""
    if scheduled_for is not None:
        scheduled_for = parse_queue_time(scheduled_for, require_offset=True).isoformat()
    stored = json.dumps(media_paths) if media_paths is not None else None
    post_paths(stored, action_type, text)
    with con:
        if stored is not None:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT id FROM action_queue WHERE action_type='post' AND source='manual' AND media_paths=?",
                (stored,),
            ).fetchone()
            if existing:
                return existing[0]
        return con.execute(
            """INSERT INTO action_queue
                 (action_type, content, autonomy_tier, status, source, scheduled_for, strategy, media_paths)
               VALUES (?, ?, 3, 'PENDING_REVIEW', 'manual', ?, ?, ?)""",
            (action_type, text, scheduled_for, strategy or strategy_for(action_type, text), stored),
        ).lastrowid


def list_pending(con: sqlite3.Connection, limit: int = 20, *, after: int = 0) -> list[dict]:
    rows = con.execute(
        f"SELECT * FROM action_queue WHERE status IN ({marks(OPEN)}) AND id>? ORDER BY id LIMIT ?",
        (*OPEN, after, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def set_mode(con: sqlite3.Connection, mode: str) -> bool:
    assert mode in ("ACTIVE", "AWAY", "PAUSED"), f"bad mode: {mode}"
    with con:
        cur = con.execute(
            f"""UPDATE system_state SET mode=?, away_automatic=0, updated_at=datetime('now') WHERE id=1
               AND (?='PAUSED' OR (mode!='PAUSED' AND NOT EXISTS (
                 SELECT 1 FROM action_queue WHERE status IN ({marks(UNRESOLVED)})
               )))""",
            (mode, mode, *UNRESOLVED),
        )
    return cur.rowcount == 1


def enqueue_reaction(con, action: str, tweet_id: str, user_id: str | None = None,
                     expires_at: str | None = None) -> int | None:
    if action not in ("like", "bookmark"):
        raise ValueError("invalid reaction")
    inserted = con.execute(
        """INSERT OR IGNORE INTO action_queue
           (action_type, target_tweet_id, target_user_id, autonomy_tier, status, source, strategy, expires_at)
           VALUES (?, ?, ?, 1, 'APPROVED', ?, ?, ?)""",
        (action, tweet_id, user_id, "discovered" if expires_at else "manual",
         "warm_then_follow" if action == "like" else None, expires_at),
    )
    return inserted.lastrowid if inserted.rowcount else None


def known_author(con, tweet_id: str) -> str | None:
    row = con.execute(
        """SELECT author_id FROM discovered_posts WHERE tweet_id=?
           UNION ALL SELECT user_id FROM candidates WHERE last_reply_tweet_id=? LIMIT 1""",
        (tweet_id, tweet_id),
    ).fetchone()
    return row[0] if row else None


def record_response(con, user_id: str, kind: str, evidence_id: str) -> bool:
    if kind not in ("like", "reply"):
        return False
    with con:
        cur = con.execute(
            """INSERT OR IGNORE INTO warmup_responses
               (user_id, warmup_ledger_id, response_kind, evidence_id, recorded_at)
               SELECT c.user_id, l.id, ?, ?, datetime('now')
               FROM candidates c JOIN execution_ledger l ON l.target_user_id=c.user_id
               WHERE c.user_id=? AND l.action_type IN ('like','reply')
               AND (?!='reply' OR (?!=l.target_tweet_id AND ? IS NOT l.executed_tweet_id))
               ORDER BY l.executed_at DESC, l.id DESC LIMIT 1""",
            (kind, evidence_id, user_id, kind, evidence_id, evidence_id),
        )
    return cur.rowcount == 1


def relationship_ready(con, action: str, user_id: str | None) -> bool:
    if action == "unfollow":
        return con.execute(
            """SELECT 1 FROM candidates WHERE user_id=? AND followed_at IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM execution_ledger
                               WHERE action_type='unfollow' AND target_user_id=?)""",
            (user_id, user_id),
        ).fetchone() is not None
    # A follow needs a fitting candidate that answered a warm-up, or one that already follows us.
    return con.execute(
        """SELECT 1 FROM candidates c WHERE c.user_id=? AND c.fit_score>0 AND c.followed_at IS NULL
             AND (c.follows_us_at IS NOT NULL OR EXISTS (
                 SELECT 1 FROM warmup_responses r
                 JOIN execution_ledger l ON l.id=r.warmup_ledger_id AND l.target_user_id=c.user_id
                 WHERE r.user_id=c.user_id AND l.action_type IN ('like','reply')
                   AND r.recorded_at>=l.executed_at))""",
        (user_id,),
    ).fetchone() is not None


def enqueue_relationship(con, action: str, user_id: str, *, source: str = "manual",
                         status: str = "PENDING_REVIEW") -> int | None:
    if action not in ("follow", "unfollow") or status not in ("PENDING_REVIEW", "APPROVED"):
        raise ValueError("invalid relationship action")
    with con:
        con.execute("BEGIN IMMEDIATE")
        if not relationship_ready(con, action, user_id):
            return None
        cur = con.execute(
            """INSERT INTO action_queue (action_type, target_user_id, autonomy_tier, source, strategy, status)
               SELECT ?, ?, 3, ?, ?, ?
               WHERE NOT EXISTS (SELECT 1 FROM action_queue WHERE action_type=? AND target_user_id=?
                   AND status IN ('PENDING_REVIEW','HELD','APPROVED','AUTO_RELEASED',
                                  'EXECUTING','EXECUTION_UNKNOWN','EXECUTED'))""",
            (action, user_id, source,
             "warm_then_follow" if action == "follow" and source != "followback" else None,
             status, action, user_id),
        )
    return cur.lastrowid if cur.rowcount else None


def propose_due_unfollow(con, now: datetime) -> None:
    con.execute(
        """INSERT INTO action_queue (action_type, target_user_id, autonomy_tier, source)
           SELECT 'unfollow', c.user_id, 3, 'discovered' FROM candidates c
           WHERE c.followed_back=0 AND datetime(c.followback_checked_at)>=datetime(c.followed_at, '+14 days')
             AND datetime(c.followback_checked_at)<=datetime(?)
             AND NOT EXISTS (SELECT 1 FROM action_queue q WHERE q.action_type='unfollow'
                             AND (q.target_user_id=c.user_id OR q.status IN ('PENDING_REVIEW','HELD','APPROVED')))
             AND NOT EXISTS (SELECT 1 FROM execution_ledger l
                             WHERE l.action_type='unfollow' AND l.target_user_id=c.user_id)
           ORDER BY c.followed_at, c.user_id LIMIT 1""",
        (now.isoformat(),),
    )

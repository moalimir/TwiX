"""Phase 3 integration checks with a temporary database and fake Telegram."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import patch

from test_scheduler import CFG, LEDGER_FMT, NOW, _add, _con
from services.operator import bot, queue_ops, review, scheduler
from services.operator.executor import make_executor


def config():
    cfg = deepcopy(CFG)
    cfg["mode"] = {"timezone": "Europe/London", "waking_hours": [8, 23], "away_after_hours": 24}
    return cfg


class BadRequest(Exception):
    pass


class FakeTelegram:
    id = 42

    def __init__(self, check_request=lambda: None):
        self.sent = []
        self.edited = []
        self.failed = False
        self.check_request = check_request

    async def send_message(self, **message):
        self.check_request()
        if self.failed:
            self.failed = False
            raise OSError("test transport failure")
        self.sent.append(message)
        return Obj(message_id=len(self.sent))

    async def edit_message_text(self, **message):
        self.check_request()
        self.edited.append(message)


TELEGRAM = {
    "telegram": Obj(InlineKeyboardButton=lambda text, **kwargs: Obj(text=text, **kwargs),
                    InlineKeyboardMarkup=lambda rows: rows, ForceReply=lambda: "force reply"),
    "telegram.error": Obj(BadRequest=BadRequest),
}


def _connector(root):
    def connect():
        con = sqlite3.connect(root / "state.db")
        con.row_factory = sqlite3.Row
        return con
    return connect


def test_telegram_review_dry_run(tmp_path):
    cfg = config()
    cfg["mode"]["waking_hours"] = [0, 24]
    connect = _connector(tmp_path)
    review_connections = []

    def open_review():
        con = connect()
        review_connections.append(con)
        return con

    def check_request():
        assert not review_connections[-1].in_transaction

    now = datetime.now(timezone.utc)
    with closing(_con(tmp_path)) as con:
        draft = _add(con, status="PENDING_REVIEW", autonomy_tier=2,
                     auto_release_at=(now + timedelta(minutes=20)).isoformat())
        dropped = _add(con, status="PENDING_REVIEW")
        stale = _add(con, status="PENDING_REVIEW", expires_at=(now - timedelta(seconds=1)).isoformat())
        with con:
            con.execute("INSERT INTO audit_log (kind,result) VALUES ('visibility','visible')")

    async def run():
        transport = FakeTelegram(check_request)
        app = Obj(bot=transport, bot_data={"cfg": cfg})
        messages = []

        async def reply(text, **kwargs):
            messages.append((text, kwargs))

        async def answer(text):
            messages.append((text, {}))

        update = Obj(effective_chat=Obj(id=7, type="private"), effective_user=Obj(id=7),
                     effective_message=Obj(reply_text=reply))
        context = Obj(application=app, bot=transport, args=[])

        async def click(data):
            update.callback_query = Obj(data=data, answer=answer)
            await bot.on_button(update, context)

        transport.failed = True
        await bot.push_new_cards(app, cfg, now)
        with closing(connect()) as con:
            assert con.execute("SELECT COUNT(*) FROM review_cards WHERE action_id=?", (draft,)).fetchone()[0] == 0
        await bot.push_new_cards(app, cfg, now)
        await bot.push_new_cards(Obj(bot=transport), cfg, now)
        assert len(transport.sent) == 3
        first = next(msg for msg in transport.sent if msg["text"].startswith(f"#{draft} "))
        assert "Manual approval required" in first["text"]
        approve = first["reply_markup"][0][0].callback_data

        await click(f"edit:{draft}")
        prompt, markup = messages[-1]
        assert markup == {"reply_markup": "force reply"}
        with closing(connect()) as con:
            assert con.execute("SELECT status FROM action_queue WHERE id=?", (draft,)).fetchone()[0] == "HELD"
        update.effective_message.reply_to_message = Obj(text=prompt, from_user=Obj(id=99))
        update.effective_message.text = "Replacement content"
        await bot.edit_reply(update, context)
        assert "Updated" not in messages[-1][0]
        update.effective_message.reply_to_message.from_user.id = transport.id
        await bot.edit_reply(update, context)
        with closing(connect()) as con:
            edited = con.execute("SELECT content, autonomy_tier, auto_release_at FROM action_queue WHERE id=?",
                                 (draft,)).fetchone()
            assert tuple(edited) == ("Replacement content", 3, None)
        await click(approve)
        assert "unchanged" in messages[-1][0]
        await click(f"approve:{draft}:{queue_ops.draft_revision('Replacement content')}")
        await click(f"hold:{dropped}")
        await click(f"drop:{dropped}")
        await bot.cmd_status(update, context)
        assert "Dispatch dry run" in messages[-1][0]
        assert "12 writes" in messages[-1][0] and "visibility visible" in messages[-1][0]
        cfg["discovery"] = {"primary_handle": "primary"}
        cfg["candidates"] = {"follower_band": [300, 15000]}
        await bot.cmd_status(update, context)
        assert "awaits the first primary follower count" in messages[-1][0]
        for count in (14, 15):
            with closing(connect()) as con, con:
                con.execute("UPDATE system_state SET primary_follower_count=? WHERE id=1", (count,))
            await bot.cmd_status(update, context)
            assert ("/draft_public" in messages[-1][0]) == (count == 14)

        await bot.cmd_killswitch(update, context)
        with closing(connect()) as con:
            execute = make_executor(cfg)
            assert scheduler.dispatch_one(con, cfg, execute)["status"] == "paused"
        await bot.cmd_resume(update, context)
        with closing(connect()) as con:
            assert scheduler.dispatch_one(con, cfg, execute) == {"status": "dry_run", "id": draft}
            rows = dict(con.execute("SELECT id,status FROM action_queue"))
            assert rows == {draft: "DRY_RUN", dropped: "REJECTED", stale: "EXPIRED"}
            assert con.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM audit_log WHERE kind='dry_run'").fetchone()[0] == 1
            assert con.execute("SELECT auto_release_enabled FROM system_state").fetchone()[0] == 0
        await bot.push_new_cards(app, cfg, now)
        assert any("EXPIRED" in item["text"] and item["reply_markup"] is None for item in transport.edited)
        assert len(review_connections) == 4  # One connection per notification pass.

    with (patch.object(bot, "connect", side_effect=connect), patch.object(review, "connect", side_effect=open_review),
          patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "7"}), patch.dict(sys.modules, TELEGRAM)):
        asyncio.run(run())


def test_morning_digest_and_veto_receipt(tmp_path):
    cfg = config()
    cfg["telegram"] = {"morning_digest": True, "digest_hour": 8}
    morning = NOW.replace(hour=8)
    with closing(_con(tmp_path)) as con:
        digest_ids = [_add(con, status="PENDING_REVIEW") for _ in range(2)]
        with con:
            con.executemany("UPDATE action_queue SET created_at=? WHERE id=?",
                            [((morning - timedelta(hours=9)).isoformat(), qid) for qid in digest_ids])
    connect = _connector(tmp_path)
    transport = FakeTelegram()
    app = Obj(bot=transport)
    with (patch.object(review, "connect", side_effect=connect),
          patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "7"}), patch.dict(sys.modules, TELEGRAM)):
        asyncio.run(review.push_new_cards(app, cfg, morning - timedelta(minutes=1)))
        assert transport.sent == []
        asyncio.run(review.push_new_cards(app, cfg, morning))
        asyncio.run(review.push_new_cards(Obj(bot=transport), cfg, morning + timedelta(minutes=2)))
        assert len(transport.sent) == 1 and "Morning digest · 2 drafts" in transport.sent[0]["text"]

        with closing(connect()) as con:
            timed = _add(con, status="PENDING_REVIEW", autonomy_tier=2, auto_release_at=(morning + timedelta(minutes=20)).isoformat(),
                         expires_at=(morning + timedelta(minutes=55)).isoformat())
            with con:
                con.execute("UPDATE system_state SET auto_release_enabled=1")
                con.execute("UPDATE action_queue SET created_at=? WHERE id=?", (morning.isoformat(), timed))
            assert scheduler.promote_tier2(con, morning + timedelta(minutes=25), require_delivery=True,
                                           review_chat_id="7") == 0
        delivered = morning + timedelta(minutes=10)
        asyncio.run(review.push_new_cards(app, cfg, delivered))
        assert "Auto-release in 20 min" in transport.sent[-1]["text"]
        with closing(connect()) as con:
            assert scheduler.promote_tier2(con, morning + timedelta(minutes=29), require_delivery=True,
                                           review_chat_id="7") == 0
            assert scheduler.promote_tier2(con, morning + timedelta(minutes=30), require_delivery=True,
                                           review_chat_id="7") == 1


def test_awake_away_and_durable_cooldown(tmp_path):
    cfg = config()
    cfg["budgets"]["away"]["cooldown_minutes"] = [8, 20]
    chosen = []
    def jitter(lo, hi):
        chosen.append((lo, hi))
        return lo
    with closing(_con(tmp_path)) as con:
        _add(con)
        _add(con)
        with con:
            con.execute("UPDATE system_state SET last_human_interaction_at=?", ((NOW - timedelta(days=1)).isoformat(),))
        execute = make_executor(cfg)
        assert scheduler.dispatch_one(con, cfg, execute, NOW.replace(hour=7))["status"] == "outside_waking_hours"
        assert scheduler.dispatch_one(con, cfg, execute, NOW, jitter=jitter)["status"] == "dry_run"
        assert chosen == [(8, 20)]
        assert tuple(con.execute("SELECT mode,away_automatic FROM system_state").fetchone()) == ("AWAY", 1)
    with closing(_connector(tmp_path)()) as con:
        assert scheduler.dispatch_one(con, cfg, execute, NOW + timedelta(minutes=7))["status"] == "cooldown"
        queue_ops.touch_human(con)
        assert con.execute("SELECT mode FROM system_state").fetchone()[0] == "ACTIVE"
        assert scheduler.dispatch_one(con, cfg, execute, NOW + timedelta(minutes=8))["status"] == "dry_run"
        queue_ops.set_mode(con, "AWAY")
        queue_ops.touch_human(con)
        assert con.execute("SELECT mode FROM system_state").fetchone()[0] == "AWAY"


def test_audience_timing_and_evergreen_spacing(tmp_path):
    cfg = config()
    cfg["execution"]["golden_hour"] = True
    with closing(_con(tmp_path)) as con:
        a = _add(con, action_type="post", source="manual")
        b = _add(con, action_type="post", source="manual")
        discovered = _add(con)
        with con:
            con.execute("INSERT INTO execution_ledger (action_type,executed_tweet_id,executed_at) "
                        "VALUES ('post','500','2025-12-31 14:05:00')")
            con.execute("INSERT INTO outcomes (executed_tweet_id, likes, sample_stage) VALUES ('500',4,'1h')")
        execute = make_executor(cfg)
        assert scheduler.dispatch_one(con, cfg, execute, NOW)["id"] == discovered
        assert scheduler.dispatch_one(con, cfg, execute, NOW)["status"] == "idle"
        peak = NOW.replace(hour=14)
        assert scheduler.dispatch_one(con, cfg, execute, peak)["id"] == a
        assert scheduler.dispatch_one(con, cfg, execute, peak + timedelta(minutes=30))["status"] == "idle"
        assert con.execute("SELECT status FROM action_queue WHERE id=?", (b,)).fetchone()[0] == "APPROVED"


def test_relationships_need_confirmed_warmup_and_review(tmp_path):
    cfg = config()
    cfg["mode"]["waking_hours"] = [0, 24]
    cfg["execution"]["dry_run"] = False
    cfg["content"] = {"tier1_live_enabled": True}
    now = datetime.now(timezone.utc)
    with closing(_con(tmp_path)) as con:
        with con:
            con.execute("INSERT INTO audit_log (kind,result,sampled_at) VALUES ('audit_health','ok',?)",
                        (now.strftime(LEDGER_FMT),))
            con.execute("INSERT INTO candidates (user_id,fit_score) VALUES ('9',1)")
            like = queue_ops.enqueue_reaction(con, "like", "123", "9")
        assert queue_ops.enqueue_relationship(con, "follow", "9") is None
        assert not queue_ops.record_response(con, "9", "reply", "456")
        fake_confirmed = lambda *_: {"ok": True}
        assert scheduler.dispatch_one(con, cfg, fake_confirmed, now)["id"] == like
        assert queue_ops.enqueue_relationship(con, "follow", "9") is None
        assert queue_ops.record_response(con, "9", "reply", "456")
        qid = queue_ops.enqueue_relationship(con, "follow", "9")
        assert qid and queue_ops.enqueue_relationship(con, "follow", "9") is None
        assert scheduler.dispatch_one(con, cfg, fake_confirmed, now)["status"] == "idle"
        assert queue_ops.approve(con, qid)
        queue_ops.set_mode(con, "AWAY")
        reply = _add(con)
        assert scheduler.dispatch_one(con, cfg, lambda *_: {"tweet_id": "222"}, now)["id"] == reply
        assert scheduler.dispatch_one(con, cfg, fake_confirmed, now)["status"] == "cap_reached"
        queue_ops.set_mode(con, "ACTIVE")
        assert scheduler.dispatch_one(con, cfg, fake_confirmed, now)["id"] == qid
        with con:
            con.execute("UPDATE candidates SET followed_at=?, followback_checked_at=?, followed_back=0 WHERE user_id='9'",
                        ((now - timedelta(days=16)).strftime(LEDGER_FMT), (now - timedelta(days=1)).strftime(LEDGER_FMT)))
        assert scheduler.dispatch_one(con, cfg, fake_confirmed, now)["status"] == "idle"
        unfollow = con.execute("SELECT id,status,autonomy_tier FROM action_queue WHERE action_type='unfollow'").fetchone()
        assert tuple(unfollow)[1:] == ("PENDING_REVIEW", 3)
        assert queue_ops.approve(con, unfollow["id"])
        assert scheduler.dispatch_one(con, cfg, fake_confirmed, now)["id"] == unfollow["id"]
        # a follower who already follows us needs no warm-up before a follow-back
        with con:
            con.execute("INSERT INTO candidates (user_id,fit_score,follows_us_at) VALUES ('8',0.5,?)", (now.isoformat(),))
        back = queue_ops.enqueue_relationship(con, "follow", "8", source="followback", status="APPROVED")
        assert con.execute("SELECT strategy FROM action_queue WHERE id=?", (back,)).fetchone()[0] is None
        assert scheduler.dispatch_one(con, cfg, fake_confirmed, now)["id"] == back


if __name__ == "__main__":
    from tempfile import TemporaryDirectory

    for test in (test_telegram_review_dry_run, test_morning_digest_and_veto_receipt,
                 test_awake_away_and_durable_cooldown, test_audience_timing_and_evergreen_spacing,
                 test_relationships_need_confirmed_warmup_and_review):
        with TemporaryDirectory() as root:
            test(Path(root))
    print("all Phase 3 tests passed")

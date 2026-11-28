"""Offline Phase 4 fault injection and growth policy checks."""
from __future__ import annotations

import asyncio
import math
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import patch

from test_scheduler import CFG, LEDGER_FMT, NOW, _add, _con
from services.auditor import audit, learn, main
from services.common.db import audit_healthy
from services.operator import bot, review, scheduler, stats
from services.operator.executor import make_executor


def stamp(minutes_ago=0):
    return (NOW - timedelta(minutes=minutes_ago)).strftime(LEDGER_FMT)


def led(con, tweet_id, atype="reply", *, target="900", minutes=65):
    con.execute("""INSERT INTO execution_ledger (action_type,target_tweet_id,executed_tweet_id,executed_at)
                   VALUES (?,?,?,?)""", (atype, target, tweet_id, stamp(minutes)))


class RateLimited(Exception):
    status_code = 429


def test_visibility_cadence_and_breaker_alert(tmp_path):
    cfg = deepcopy(CFG)
    cfg["audit"] = {"visibility_per_day": 2}
    with closing(_con(tmp_path)) as con:
        with con:
            led(con, "100", minutes=5)

        class Burner:
            visible = True
            calls = 0

            async def tweet_replies(self, _parent, limit):
                assert not con.in_transaction and limit == 50
                self.calls += 1
                if self.visible:
                    yield Obj(id_str="100")

            async def tweet_details(self, id):
                assert not con.in_transaction
                return Obj(likeCount=1, replyCount=0, retweetCount=0, quoteCount=0)

        api = Burner()
        results = asyncio.run(audit.audit_visibility(api, con, cfg, NOW))
        assert results["ok"] and results["checked"] == 1
        assert asyncio.run(audit.audit_visibility(api, con, cfg, NOW + timedelta(hours=1)))["checked"] == 0
        api.visible = False
        asyncio.run(main.run_pass(api, con, cfg, NOW + timedelta(hours=12), tmp_path / "persona.md"))
        assert api.calls == 2
        assert tuple(con.execute("SELECT mode,breaker_reason FROM system_state").fetchone()) == (
            "PAUSED", "visibility_fail")
        assert scheduler.dispatch_one(con, cfg, lambda *_: (_ for _ in ()).throw(AssertionError("sent")), NOW) == {
            "status": "paused"}

        class Telegram:
            failed = False
            sent = []

            async def send_message(self, **fields):
                assert not con.in_transaction
                if not self.failed:
                    self.failed = True
                    raise OSError("simulated delivery failure")
                self.sent.append(fields)

        app = Obj(bot=Telegram())
        connect = lambda: sqlite3.connect(tmp_path / "state.db")
        with patch.object(review, "connect", side_effect=connect), patch.object(review, "review_chat_id", return_value="7"):
            try:
                asyncio.run(review.push_breaker_alerts(app))
            except OSError:
                pass
            else:
                raise AssertionError("expected fake Telegram failure")
            assert con.execute("SELECT COUNT(*) FROM breaker_alerts").fetchone()[0] == 0
            asyncio.run(review.push_breaker_alerts(app))
            asyncio.run(review.push_breaker_alerts(app))
        assert len(app.bot.sent) == 1 and "visibility fail" in app.bot.sent[0]["text"]
        with con:
            assert not scheduler.clear(con)
        recovery = NOW + timedelta(hours=12, minutes=15)
        assert not audit_healthy(con, recovery)
        api.visible = True
        asyncio.run(main.run_pass(api, con, cfg, recovery, tmp_path / "persona.md"))
        assert api.calls == 3 and audit_healthy(con, recovery)
        with con:
            assert scheduler.clear(con)


def test_killswitch_blocks_a_delayed_launch(tmp_path):
    with closing(_con(tmp_path)) as con:
        qid = _add(con, target_tweet_id="100")
        replies = []

        async def reply(text):
            replies.append(text)

        update = Obj(effective_chat=Obj(id=7, type="private"), effective_user=Obj(id=7),
                     effective_message=Obj(reply_text=reply))
        real_check = scheduler.claim_can_launch

        def turn_off(db, claim_id):
            assert not db.in_transaction and claim_id == qid
            with patch.object(bot, "review_chat_id", return_value="7"), patch.object(
                bot, "connect", side_effect=lambda: sqlite3.connect(tmp_path / "state.db"),
            ):
                asyncio.run(bot.cmd_killswitch(update, None))
            return real_check(db, claim_id)

        with patch.object(scheduler, "claim_can_launch", side_effect=turn_off), patch.object(
            scheduler, "_record_execution",
        ) as save:
            result = scheduler.dispatch_one(con, CFG, make_executor(CFG), NOW)
            assert result == {"status": "paused"}
            save.assert_not_called()
        assert f"Action #{qid} was already claimed" in replies[0]
        assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "APPROVED"
        assert con.execute("SELECT COUNT(*) FROM audit_log WHERE kind='dry_run'").fetchone()[0] == 0


def test_live_requires_fresh_auditor_pass(tmp_path):
    cfg = deepcopy(CFG)
    cfg["execution"]["dry_run"] = False
    with closing(_con(tmp_path)) as con:
        qid = _add(con, target_tweet_id="100")
        with con:
            audit.record_audit(con, "audit_health", "ok", NOW - timedelta(minutes=31))
        with patch.object(scheduler, "_record_execution") as save:
            assert scheduler.dispatch_one(con, cfg, lambda *_: {"tweet_id": "101"}, NOW) == {"status": "audit_stale"}
            save.assert_not_called()
        assert tuple(con.execute("SELECT mode,breaker_reason FROM system_state").fetchone()) == ("PAUSED", "audit_stale")
        assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "APPROVED"
        asyncio.run(main.run_pass(object(), con, cfg, NOW, tmp_path / "persona.md"))
        assert audit_healthy(con, NOW)
        with con:
            assert scheduler.clear(con)
        assert scheduler.dispatch_one(con, cfg, lambda *_: {"tweet_id": "101"}, NOW)["status"] == "executed"


def test_auditor_fails_closed_on_rate_limit(tmp_path):
    with closing(_con(tmp_path)) as con:
        with con:
            led(con, "100")
        class Burner:
            async def tweet_replies(self, *_args, **_kwargs):
                if False:
                    yield
                raise RateLimited("fixture")

        cfg = deepcopy(CFG)
        asyncio.run(main.run_pass(Burner(), con, cfg, NOW, tmp_path / "persona.md"))
        assert tuple(con.execute("SELECT mode,breaker_reason FROM system_state").fetchone()) == ("PAUSED", "http_429")
        assert con.execute("SELECT result FROM audit_log WHERE kind='breaker'").fetchone()[0] == "http_429"
        assert not audit_healthy(con, NOW)


def test_outcome_stages_reach_and_missing_observations(tmp_path):
    with closing(_con(tmp_path)) as con:
        with con:
            con.execute("INSERT INTO discovered_posts (tweet_id,velocity) VALUES ('900',2)")
            for index, age in enumerate((65, 70, 75, 1450, 5000)):
                led(con, str(100 + index), minutes=age)

        class Burner:
            async def tweet_details(self, id):
                assert not con.in_transaction
                return Obj(likeCount=0, replyCount=0, retweetCount=0, quoteCount=0)

        cfg = deepcopy(CFG)
        assert asyncio.run(audit.sample_due(Burner(), con, cfg, NOW)) == {
            "sampled": 4, "reach_decayed": True, "unavailable": False}
        seen = dict(con.execute("SELECT executed_tweet_id,sample_stage FROM outcomes"))
        assert seen == {"100": "1h", "101": "1h", "102": "1h", "103": "24h"}
        assert con.execute("SELECT breaker_reason FROM system_state").fetchone()[0] == "reach_decay"
        assert asyncio.run(audit.sample_due(Burner(), con, cfg, NOW)) == {
            "sampled": 0, "reach_decayed": False, "unavailable": False}
        assert con.execute("SELECT COUNT(*) FROM audit_log WHERE kind='breaker'").fetchone()[0] == 1


def test_follower_history_and_partial_followback_scan(tmp_path):
    cfg = deepcopy(CFG)
    cfg["discovery"] = {"primary_handle": "@primary"}
    with closing(_con(tmp_path)) as con:
        old = stamp(15 * 1440)
        with con:
            for uid in ("1", "2"):
                con.execute("INSERT INTO candidates (user_id,followed_at) VALUES (?,?)", (uid, old))
                con.execute("INSERT INTO execution_ledger (action_type,target_user_id,executed_at) VALUES ('follow',?,?)",
                            (uid, old))
            con.execute("INSERT INTO follower_snapshots VALUES ('7',?,1)", (old,))

        class Burner:
            ids = ["1"]
            async def user_by_login(self, handle):
                assert handle == "primary" and not con.in_transaction
                return Obj(id=7, id_str="7", followersCount=3, protected=False)

            async def followers(self, uid, limit):
                assert uid == 7 and limit == 5000 and not con.in_transaction
                for user_id in self.ids:
                    yield Obj(id_str=user_id)

        api = Burner()
        assert asyncio.run(audit.sample_followers(api, con, cfg, NOW)) == 1
        assert dict(con.execute("SELECT user_id,followed_back FROM candidates")) == {"1": 1, "2": None}
        api.ids = ["1", "3", "4"]
        assert asyncio.run(audit.sample_followers(api, con, cfg, NOW + timedelta(hours=12))) == 0
        tomorrow = NOW + timedelta(days=1)
        assert asyncio.run(audit.sample_followers(api, con, cfg, tomorrow)) == 1
        s = stats.compute(con, tomorrow)
        assert s["followback_pct"] == 50.0 and s["follower_delta"] == 2


def test_policy_changes_play_mix_and_freshness_with_mature_evidence(tmp_path):
    cfg = deepcopy(CFG)
    cfg.update(discovery={"max_post_age_minutes": 45},
               growth={"bandit_enabled": True, "bandit_min_outcomes": 9, "bandit_explore_rate": 0})
    with closing(_con(tmp_path)) as con:
        with con:
            for index in range(9):
                tid = str(100 + index)
                if index < 6:
                    kind, content, parent = "reply", "A technical contribution", f"{index + 500}"
                    age = 10 if index < 3 else 35
                    engagement = int(index < 3)
                    con.execute("INSERT INTO discovered_posts (tweet_id,posted_at,velocity) VALUES (?,?,1)",
                                (parent, stamp(1500 + age)))
                else:
                    kind, content, parent, engagement = "post", "Where can this design break?", None, 1
                led(con, tid, kind, target=parent, minutes=1500)
                con.execute(
                    """INSERT INTO action_queue
                       (action_type,content,executed_tweet_id,autonomy_tier,status,strategy)
                       VALUES (?,?,?,3,'EXECUTED','legacy_label')""", (kind, content, tid),
                )
                audit.record_outcome(con, tid, kind, {"likes": engagement, "replies": 0, "reposts": 0}, "24h", NOW)

        policy = learn.growth_policy(con, cfg)
        assert policy and math.isclose(policy.reply_share, 0.55)
        assert policy.max_age_minutes == 22
        assert policy.scores == {"early_reply_mid_tier": 0.5, "question_post": 1.0}
        assert learn.growth_policy(con, {**cfg, "growth": {**cfg["growth"], "bandit_min_outcomes": 10}}) is None
        quote = _add(con, action_type="quote")
        better = _add(con, action_type="reply")
        execute = make_executor(cfg)
        assert scheduler.dispatch_one(con, cfg, execute, NOW)["id"] == better
        assert con.execute("SELECT strategy FROM action_queue WHERE id=?", (better,)).fetchone()[0] == "early_reply_mid_tier"
        with con:
            for tid in ("600", "601", "602"):
                led(con, tid, minutes=15)
        post = _add(con, action_type="post", source="ideation")
        assert scheduler.dispatch_one(con, cfg, execute, NOW)["id"] == post
        assert con.execute("SELECT status FROM action_queue WHERE id=?", (quote,)).fetchone()[0] == "APPROVED"


if __name__ == "__main__":
    from tempfile import TemporaryDirectory

    for test in (test_visibility_cadence_and_breaker_alert, test_killswitch_blocks_a_delayed_launch,
                 test_live_requires_fresh_auditor_pass, test_auditor_fails_closed_on_rate_limit,
                 test_outcome_stages_reach_and_missing_observations,
                 test_follower_history_and_partial_followback_scan, test_policy_changes_play_mix_and_freshness_with_mature_evidence):
        with TemporaryDirectory() as path:
            test(Path(path))
    print("all Phase 4 tests passed")

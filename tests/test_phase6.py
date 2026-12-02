"""Offline Telegram media intake, approval, and dispatch."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

from test_phase3 import TELEGRAM, FakeTelegram, _con, _connector, config

from services.intelligence.gate import lint_media_post
from services.operator import bot, media, queue_ops, review, scheduler
from services.operator.executor import make_executor


def test_media_caption_lint():
    paths = ["image.jpg"]
    assert lint_media_post("x" * 280, paths) == []
    assert lint_media_post("x" * 281, paths) == ["length"]
    assert lint_media_post("  ", paths) == ["length"]
    assert lint_media_post("Caption", []) == ["media_required"]
    assert lint_media_post("See docs.example.com/guide", paths) == ["link_in_original"]
    assert lint_media_post("Caption", paths, has_link=True) == ["link_in_original"]


def test_media_forward_review_and_dry_run(tmp_path):
    cfg = config()
    cfg["mode"]["waking_hours"] = [0, 24]
    folder = tmp_path / "media"
    connect = _connector(tmp_path)
    now = datetime.now(timezone.utc)
    with closing(_con(tmp_path)) as con, con:
        con.execute("UPDATE system_state SET auto_release_enabled=1 WHERE id=1")
        con.execute("INSERT INTO audit_log (kind,result) VALUES ('audit_health','ok')")

    async def run():
        replies, downloads = [], []
        telegram = FakeTelegram()
        app = Obj(bot=telegram, bot_data={"cfg": cfg})
        context = Obj(application=app, bot=telegram)

        async def reply(text):
            replies.append(text)

        async def get_file(file_id):
            # A download must leave SQLite available to other services.
            with closing(connect()) as probe, probe:
                probe.execute("BEGIN IMMEDIATE")
            downloads.append(file_id)
            fail = len(downloads) == 1

            async def download_to_drive(*, custom_path):
                assert custom_path.parent == folder
                await asyncio.sleep(0)
                custom_path.write_bytes(b"partial" if fail else file_id.encode())
                if fail:
                    raise OSError("interrupted download")

            return Obj(download_to_drive=download_to_drive)

        telegram.get_file = get_file
        message = Obj(message_id=15, photo=[Obj(file_id="thumbnail"), Obj(file_id="full-photo")], document=None,
                      caption="A forwarded caption", caption_entities=[], forward_origin=Obj(type="channel"),
                      reply_text=reply)
        update = Obj(effective_chat=Obj(id=7, type="private"), effective_user=Obj(id=8), effective_message=message)
        await bot.ingest_media(update, context)
        assert not downloads and not folder.exists()
        update.effective_user.id = 7
        message.caption_entities = [Obj(type="text_link")]
        await bot.ingest_media(update, context)
        assert "no links" in replies[-1] and not downloads
        message.caption_entities = []

        await bot.ingest_media(update, context)
        assert "download failed" in replies[-1] and not list(folder.iterdir())
        with closing(connect()) as con:
            assert con.execute("SELECT COUNT(*) FROM action_queue").fetchone()[0] == 0
        await bot.ingest_media(update, context)
        await bot.ingest_media(update, context)
        assert replies[-2] == replies[-1] and downloads == ["full-photo", "full-photo"]

        with closing(connect()) as con:
            row, = con.execute("SELECT * FROM action_queue").fetchall()
            qid = row["id"]
            path = folder / "7-15.jpg"
            assert json.loads(row["media_paths"]) == [str(path)] and path.read_bytes() == b"full-photo"
            assert tuple(row[k] for k in ("action_type", "autonomy_tier", "status", "source", "target_tweet_id")) == (
                "post", 3, "PENDING_REVIEW", "manual", None,
            )
            assert not queue_ops.edit(con, qid, "https://example.com")
            assert scheduler.dispatch_one(con, cfg, make_executor(cfg), now)["status"] == "idle"

        await review.push_new_cards(app, cfg, now)
        card, = telegram.sent
        assert all(text in card["text"] for text in ("post with media", "Attachments: 1", "A forwarded caption",
                                                    "Live media upload unverified"))
        stale_approval = card["reply_markup"][0][0].callback_data
        revised = "A revised media caption"
        context.args = [str(qid), revised]
        await bot.cmd_edit(update, context)
        assert replies[-1] == f"Edited #{qid}."
        update.callback_query = Obj(data=stale_approval, answer=reply)
        await bot.on_button(update, context)
        assert "unchanged" in replies[-1]
        with closing(connect()) as con:
            assert tuple(con.execute("SELECT content, status, media_paths FROM action_queue").fetchone()) == (
                revised, "PENDING_REVIEW", json.dumps([str(path)]),
            )

        context.args = [str(qid)]
        await bot.cmd_queue(update, context)
        assert revised in telegram.sent[-1]["text"]
        update.callback_query.data = telegram.sent[-1]["reply_markup"][0][0].callback_data
        await bot.on_button(update, context)
        with closing(connect()) as con:
            assert con.execute("SELECT status FROM action_queue").fetchone()[0] == "APPROVED"
            live_cfg = {**cfg, "execution": {**cfg["execution"], "dry_run": False}}
            unwired = Mock()
            assert scheduler.dispatch_one(con, live_cfg, unwired, now) == {"status": "idle"}
            unwired.assert_not_called()
            assert scheduler.dispatch_one(con, cfg, make_executor(cfg), now) == {"status": "dry_run", "id": qid}
            assert con.execute("SELECT status FROM action_queue").fetchone()[0] == "DRY_RUN"
            assert con.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 0
            sample, = con.execute("SELECT result FROM audit_log WHERE kind='dry_run'").fetchone()
            assert json.loads(sample) == {"action": "post", "user_id": None, "content": revised,
                                          "media_paths": [str(path)]}
        await bot.ingest_media(update, context)
        assert downloads == ["full-photo", "full-photo"]

        message.message_id = 16
        message.photo = []
        message.document = Obj(file_id="image-document", mime_type="image/png", file_name="../../escape.png")
        await asyncio.gather(bot.ingest_media(update, context), bot.ingest_media(update, context))
        assert replies[-2] == replies[-1]
        assert sorted(p.name for p in folder.iterdir()) == ["7-15.jpg", "7-16.png"]
        assert (folder / "7-16.png").read_bytes() == b"image-document"
        with closing(connect()) as con:
            assert [tuple(row) for row in con.execute("SELECT status, content FROM action_queue ORDER BY id")] == [
                ("DRY_RUN", revised), ("PENDING_REVIEW", message.caption),
            ]

        enqueue = queue_ops.enqueue_manual

        def enqueue_after_loss(con, caption, *, media_paths):
            Path(media_paths[0]).unlink()
            return enqueue(con, caption, media_paths=media_paths)

        message.message_id = 17
        with patch.object(queue_ops, "enqueue_manual", side_effect=enqueue_after_loss):
            await bot.ingest_media(update, context)
        assert replies[-1] == "Image unavailable. Send the image again to retry."
        with closing(connect()) as con:
            assert con.execute("SELECT COUNT(*) FROM action_queue").fetchone()[0] == 2
        await bot.ingest_media(update, context)
        assert replies[-1].startswith("Media post #")
        with closing(connect()) as con:
            assert con.execute("SELECT COUNT(*) FROM action_queue").fetchone()[0] == 3

    error_module = Obj(BadRequest=TELEGRAM["telegram.error"].BadRequest,
                       TelegramError=type("TelegramError", (Exception,), {}))
    with (patch.object(media, "MEDIA_DIR", folder), patch.object(bot, "connect", side_effect=connect),
          patch.object(review, "connect", side_effect=connect), patch.object(bot, "review_chat_id", return_value="7"),
          patch.object(review, "review_chat_id", return_value="7"),
          patch.dict(sys.modules, {**TELEGRAM, "telegram.error": error_module})):
        asyncio.run(run())


def test_missing_approved_media_pauses_dry_run(tmp_path):
    cfg = config()
    cfg["mode"]["waking_hours"] = [0, 24]
    now = datetime.now(timezone.utc)
    path = tmp_path / "attachment.jpg"
    path.write_bytes(b"attachment")
    with patch.object(media, "MEDIA_DIR", tmp_path), closing(_con(tmp_path)) as con:
        qid = queue_ops.enqueue_manual(con, "Caption", media_paths=[str(path)])
        assert queue_ops.approve(con, qid, now)
        path.unlink()

        assert scheduler.dispatch_one(con, cfg, make_executor(cfg), now) == {
            "status": "failed", "id": qid, "reason": "invalid_media_post",
        }
        assert con.execute("SELECT status FROM action_queue WHERE id=?", (qid,)).fetchone()[0] == "FAILED"
        assert tuple(con.execute("SELECT mode, breaker_reason FROM system_state").fetchone()) == (
            "PAUSED", "invalid_media_post",
        )
        assert con.execute("SELECT COUNT(*) FROM execution_ledger").fetchone()[0] == 0
        assert [tuple(row) for row in con.execute("SELECT kind, result FROM audit_log")] == [
            ("breaker", "invalid_media_post"),
        ]


def test_verified_media_dispatch_records_one_write(tmp_path):
    cfg = config()
    cfg["mode"]["waking_hours"] = [0, 24]
    cfg["execution"].update(dry_run=False, xactions={
        "media_upload_verified": True, "command": ["fake-adapter", "{action}", "{content}", "{media}"],
    })
    now = datetime.now(timezone.utc)
    path = tmp_path / "attachment.jpg"
    path.write_bytes(b"attachment")
    executor = Mock(return_value={"tweet_id": "456"})
    with patch.object(media, "MEDIA_DIR", tmp_path), closing(_con(tmp_path)) as con:
        with con:
            con.execute("INSERT INTO audit_log (kind, result, sampled_at) VALUES ('audit_health', 'ok', ?)",
                        (now.isoformat(),))
        qid = queue_ops.enqueue_manual(con, "Caption", media_paths=[str(path)])
        assert scheduler.dispatch_one(con, cfg, executor, now) == {"status": "idle"}
        executor.assert_not_called()
        assert queue_ops.approve(con, qid, now)

        assert scheduler.dispatch_one(con, cfg, executor, now) == {"status": "executed", "id": qid, "tweet_id": "456"}
        row, _, _ = executor.call_args.args
        assert (row["id"], row["status"], row["content"], json.loads(row["media_paths"])) == (
            qid, "EXECUTING", "Caption", [str(path)],
        )
        assert tuple(con.execute("SELECT status, executed_tweet_id FROM action_queue").fetchone()) == (
            "EXECUTED", "456",
        )
        assert scheduler.dispatch_one(con, cfg, executor, now) == {"status": "idle"}
        executor.assert_called_once()
        assert [tuple(row) for row in con.execute(
            "SELECT action_type, target_tweet_id, target_user_id, executed_tweet_id, account FROM execution_ledger"
        )] == [("post", None, None, "456", "primary")]
        assert scheduler.remaining_caps(con, now, cfg, "ACTIVE")["writes_per_day"] == 11


if __name__ == "__main__":
    test_media_caption_lint()
    for test in (test_media_forward_review_and_dry_run, test_missing_approved_media_pauses_dry_run,
                 test_verified_media_dispatch_records_one_write):
        with tempfile.TemporaryDirectory() as directory:
            test(Path(directory))
    print("phase 6 tests passed")

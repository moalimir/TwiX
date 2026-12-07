"""Offline checks for the operator's Telegram bootstrap and authorization."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
from contextlib import closing, redirect_stderr
from io import StringIO
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.operator import bot, main


TOKEN = "12345:fake-test-token"


def test_live_requires_complete_telegram_configuration():
    cfg = {"execution": {"dry_run": False}}
    with (patch.object(main, "settings", return_value=cfg),
          patch.object(bot, "build_app") as build,
          patch.object(main, "scheduler_loop", new_callable=AsyncMock) as scheduler):
        for token, chat_id in (("", "7"), (TOKEN, ""), (TOKEN, "@group"), (TOKEN, "-1007"),
                               (TOKEN, "０７"), (TOKEN, "0")):
            with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat_id}):
                try:
                    asyncio.run(main.run())
                except SystemExit as exc:
                    assert "private TELEGRAM_CHAT_ID" in str(exc)
                else:
                    raise AssertionError("Incomplete Telegram configuration allowed live startup")
        build.assert_not_called()
        scheduler.assert_not_awaited()


def test_dashboard_only_live_needs_explicit_opt_in():
    with (patch.object(bot, "build_app") as build,
          patch.object(main, "scheduler_loop", new_callable=AsyncMock) as scheduler):
        for env, flag, allowed in ((("", ""), True, True), (("", "7"), True, True), (("", ""), "true", False),
                                   (("", ""), False, False), ((TOKEN, ""), True, False)):
            cfg = {"execution": {"dry_run": False, "live_without_telegram": flag}}
            with (patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": env[0], "TELEGRAM_CHAT_ID": env[1]}),
                  patch.object(main, "settings", return_value=cfg)):
                try:
                    asyncio.run(main.run())
                except SystemExit:
                    assert not allowed, (env, flag)
                else:
                    assert allowed, (env, flag)
                    scheduler.assert_awaited_once_with(cfg)
            scheduler.reset_mock()
        build.assert_not_called()


def test_headless_scheduler_needs_explicit_false_for_live():
    with (patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}),
          patch.object(bot, "build_app") as build,
          patch.object(main, "scheduler_loop", new_callable=AsyncMock) as scheduler):
        for execution in ({}, {"dry_run": True}, {"dry_run": "false"}, {"dry_run": 0}, {"dry_run": None}):
            cfg = {"execution": execution}
            with patch.object(main, "settings", return_value=cfg):
                asyncio.run(main.run())
            scheduler.assert_awaited_once_with(cfg)
            scheduler.reset_mock()
        build.assert_not_called()


def test_live_scheduler_waits_for_private_chat_and_polling():
    cfg = {"execution": {"dry_run": False}}
    for failure in ("initialization", "private chat validation", "group", "wrong chat", "polling startup", None):
        app = MagicMock()
        app.__aenter__.return_value = app
        app.running = app.updater.running = False
        app.bot.get_chat = AsyncMock(return_value=Obj(id=7, type="private"))
        app.updater.stop = AsyncMock()
        app.stop = AsyncMock()
        secret_error = OSError(f"https://api.telegram.org/bot{TOKEN}/getChat")

        async def start():
            app.bot.get_chat.assert_awaited_once_with(7)
            app.running = True

        async def start_polling(*, allowed_updates, error_callback):
            app.start.assert_awaited_once()
            assert allowed_updates == ["message", "callback_query"]
            assert error_callback == bot.log_polling_error
            if failure == "polling startup":
                raise secret_error
            app.updater.running = True

        async def dispatch(config):
            assert config is cfg
            assert app.updater.running

        app.start = AsyncMock(side_effect=start)
        app.updater.start_polling = AsyncMock(side_effect=start_polling)
        if failure == "initialization":
            app.__aenter__.side_effect = secret_error
        elif failure == "private chat validation":
            app.bot.get_chat.side_effect = secret_error
        elif failure == "group":
            app.bot.get_chat.return_value.type = "group"
        elif failure == "wrong chat":
            app.bot.get_chat.return_value.id = 8

        with (patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "7"}),
              patch.object(main, "settings", return_value=cfg), patch.object(bot, "build_app", return_value=app),
              patch.object(main, "scheduler_loop", new=AsyncMock(side_effect=dispatch)) as scheduler,
              patch.object(main, "notify_loop", new_callable=AsyncMock) as notify):
            if failure is None:
                asyncio.run(main.run())
                scheduler.assert_awaited_once_with(cfg)
                notify.assert_awaited_once_with(app, cfg)
                app.updater.stop.assert_awaited_once()
                app.stop.assert_awaited_once()
            else:
                try:
                    asyncio.run(main.run())
                except SystemExit as exc:
                    assert TOKEN not in str(exc)
                    assert ("private operator chat" if failure in ("group", "wrong chat") else failure) in str(exc)
                    assert exc.__suppress_context__ or failure in ("group", "wrong chat")
                else:
                    raise AssertionError("Failed Telegram bootstrap allowed live startup")
                scheduler.assert_not_awaited()
                notify.assert_not_awaited()
                if failure == "polling startup":
                    app.stop.assert_awaited_once()
            if failure != "initialization":
                app.__aexit__.assert_awaited_once()


def test_operator_commands_require_the_private_chat_and_its_sender():
    with (patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "7"}), patch.object(bot, "connect") as connect):
        for chat, sender in ((None, Obj(id=7)), (Obj(id=7, type="group"), Obj(id=7)),
                             (Obj(id=7, type="private"), Obj(id=8)), (Obj(id=7, type="private"), None),
                             (Obj(id=8, type="private"), Obj(id=8))):
            update = Obj(effective_chat=chat, effective_user=sender)
            asyncio.run(bot.cmd_pause(update, None))
            asyncio.run(bot.on_button(update, None))
            asyncio.run(bot.on_plan_button(update, None))
        connect.assert_not_called()
        assert bot._authed(Obj(effective_chat=Obj(id=7, type="private"), effective_user=Obj(id=7)))


def test_stop_commands_run_while_plan_waits_for_draft_lock(tmp_path):
    from telegram import Update
    from telegram.request import BaseRequest
    from test_phase3 import _con, _connector

    async def run(command, plan_action):
        acknowledged = asyncio.Event()
        stopped = asyncio.Event()
        edited = asyncio.Event()

        async def post(_request, url, **kwargs):
            method = url.rsplit("/", 1)[-1]
            if method == "getMe":
                return {"id": 42, "first_name": "Test", "is_bot": True, "username": "test_bot"}
            if method == "answerCallbackQuery":
                acknowledged.set()
            elif method == "sendMessage":
                stopped.set()
                return message
            else:
                assert method == "editMessageText"
                edited.set()
            return True

        chat = {"id": 7, "type": "private"}
        user = {"id": 7, "is_bot": False, "first_name": "Operator"}
        message = {"message_id": 1, "date": 1, "chat": chat, "from": user}
        callback = {"id": "1", "from": user, "chat_instance": "1", "message": message,
                    "data": f"plan:{plan_action}:1"}
        text = f"/{command}"
        stop = {**message, "text": text, "entities": [{"type": "bot_command", "offset": 0, "length": len(text)}]}
        app = bot.build_app({})
        with patch.object(BaseRequest, "post", post):
            async with app:
                await app.start()
                try:
                    async with app.bot_data["draft_lock"]:
                        await app.update_queue.put(Update.de_json({"update_id": 1, "callback_query": callback}, app.bot))
                        await asyncio.wait_for(acknowledged.wait(), 2)
                        await app.update_queue.put(Update.de_json({"update_id": 2, "message": stop}, app.bot))
                        await asyncio.wait_for(stopped.wait(), 2)
                        if plan_action == "cancel":
                            await asyncio.wait_for(edited.wait(), 2)
                        with closing(connect()) as con:
                            assert con.execute("SELECT mode FROM system_state WHERE id=1").fetchone()[0] == "PAUSED"
                            status = con.execute("SELECT status FROM command_plans WHERE id=1").fetchone()[0]
                            assert status == ("CANCELLED" if plan_action == "cancel" else "PROPOSED")
                finally:
                    await app.stop()

    connect = _connector(tmp_path)
    with (patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "7"}),
          patch.object(bot, "connect", side_effect=connect)):
        for command, plan_action in (("killswitch", "run"), ("pause", "cancel")):
            with closing(_con(tmp_path)) as con, con:
                con.execute("UPDATE system_state SET mode='ACTIVE' WHERE id=1")
                con.execute("INSERT OR REPLACE INTO command_plans(id, source, request, status) "
                            "VALUES (1, 'telegram', 'test plan', 'PROPOSED')")
            asyncio.run(run(command, plan_action))


def test_high_risk_plan_requires_second_button(tmp_path):
    from test_phase3 import _con, _connector
    with closing(_con(tmp_path)) as con, con:
        con.execute("""INSERT INTO command_plans(source,request,status,steps)
            VALUES ('telegram','pause','PROPOSED','[{"command":"pause","args":{},"risk":"high"}]')""")

    async def run():
        query = Obj(data="plan:run:1", message=Obj(reply_markup=None), answer=AsyncMock(), edit_message_text=AsyncMock())
        update = Obj(callback_query=query, effective_chat=Obj(id=7, type="private"), effective_user=Obj(id=7))
        context = Obj(application=Obj(bot_data={"cfg": {}, "draft_lock": asyncio.Lock()}))
        await bot.on_plan_button(update, context)
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].callback_data == "plan:confirm:1"
        query.data = "plan:confirm:1"
        await bot.on_plan_button(update, context)
        with closing(connect()) as con:
            assert con.execute("SELECT status FROM command_plans").fetchone()[0] == "PROPOSED"
        query.message.reply_markup = markup
        await bot.on_plan_button(update, context)
        with closing(connect()) as con:
            assert con.execute("SELECT status FROM command_plans").fetchone()[0] == "DONE"

    connect = _connector(tmp_path)
    with patch.object(bot, "connect", side_effect=connect), patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "7"}):
        asyncio.run(run())


def test_operator_logs_hide_transport_urls_and_exception_tokens():
    async def run():
        url = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
        logging.getLogger("httpx").info("HTTP request %s", url)
        logging.getLogger("httpcore.connection").debug("HTTP connection %s", url)
        try:
            raise OSError(url)
        except OSError as exc:
            logging.getLogger("telegram.ext.Updater").exception("Telegram library failure")
            bot.log_polling_error(exc)
            await bot._log_handler_error(None, Obj(error=exc))
        main.log.info("scheduler running")

    output = StringIO()
    root, httpx, httpcore = (logging.getLogger(name) for name in ("", "httpx", "httpcore"))
    levels = [(logger, logger.level) for logger in (root, httpx, httpcore)]
    with (patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": TOKEN}), patch.object(main, "run", side_effect=run),
          patch.object(root, "handlers", []), redirect_stderr(output)):
        try:
            main.main()
        finally:
            for logger, level in levels:
                logger.setLevel(level)
    text = output.getvalue()
    assert TOKEN not in text and "HTTP request" not in text and "HTTP connection" not in text
    assert "Telegram library failure" in text and "bot[redacted]/getUpdates" in text
    assert "Telegram polling failed (OSError at test_operator_startup.py:" in text
    assert "Telegram update handler failed (OSError at test_operator_startup.py:" in text
    assert "scheduler running" in text


if __name__ == "__main__":
    test_live_requires_complete_telegram_configuration()
    test_dashboard_only_live_needs_explicit_opt_in()
    test_headless_scheduler_needs_explicit_false_for_live()
    test_live_scheduler_waits_for_private_chat_and_polling()
    test_operator_commands_require_the_private_chat_and_its_sender()
    with tempfile.TemporaryDirectory() as d:
        test_stop_commands_run_while_plan_waits_for_draft_lock(Path(d))
    with tempfile.TemporaryDirectory() as d:
        test_high_risk_plan_requires_second_button(Path(d))
    test_operator_logs_hide_transport_urls_and_exception_tokens()
    print("all operator startup tests passed")

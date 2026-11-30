import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from decision_helper.models import timestamp
from test_bait import bait_bot, buttons


def test_messages_go_out_five_minutes_apart_earliest_tip_first(tmp_path: Path, monkeypatch) -> None:
    import decision_helper.bot as bot_module

    now = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)  # top of the hour
    clock = {"now": now}
    monkeypatch.setattr(bot_module, "utc_now", lambda: clock["now"])
    bot = bait_bot(tmp_path, datetime.now(UTC))
    bot.send_gap = timedelta(minutes=5)
    bot._bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    tip = lambda hours: timestamp(now + timedelta(hours=hours))
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("🎣 Knicks -4", callback_data="baitre:a:-4:g3")]])

    async def scenario():
        await bot._notify("late game", commence_time=tip(4), key="alert:g1")
        await bot._notify("early game", markup, commence_time=tip(1), key="alert:g3")
        await bot._notify("middle game", commence_time=tip(2), key="alert:g2")
        await bot._notify("middle game, newer", commence_time=tip(2), key="alert:g2")

    asyncio.run(scenario())
    bot._bot.send_message.assert_not_awaited()  # queued; the job tick sends

    def tick(minutes):
        clock["now"] = now + timedelta(minutes=minutes)
        asyncio.run(bot.dispatch_outbox())
        return [call.args[1] for call in bot._bot.send_message.await_args_list]

    assert tick(0) == ["early game"]  # earliest tip-off first
    assert buttons(bot._bot.send_message.await_args.kwargs["reply_markup"]) == {"🎣 Knicks -4": "baitre:a:-4:g3"}
    assert tick(4) == ["early game"]
    assert tick(5) == ["early game", "middle game, newer"]  # replaced the older one
    assert tick(10) == ["early game", "middle game, newer", "late game"]
    assert tick(15) == ["early game", "middle game, newer", "late game"]  # queue empty
    assert bot.outbox.queued() == []


def test_a_queued_message_whose_game_tipped_is_dropped(tmp_path: Path, monkeypatch) -> None:
    import decision_helper.bot as bot_module

    now = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)
    clock = {"now": now}
    monkeypatch.setattr(bot_module, "utc_now", lambda: clock["now"])
    bot = bait_bot(tmp_path, datetime.now(UTC))
    bot.send_gap = timedelta(minutes=5)
    bot._bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))

    async def scenario():
        await bot._notify("first", commence_time=timestamp(now + timedelta(minutes=2)))
        await bot._notify("tips in 3 minutes", commence_time=timestamp(now + timedelta(minutes=3)))

    asyncio.run(scenario())
    asyncio.run(bot.dispatch_outbox())
    clock["now"] = now + timedelta(minutes=5)
    asyncio.run(bot.dispatch_outbox())
    assert [call.args[1] for call in bot._bot.send_message.await_args_list] == ["first"]
    assert bot.outbox.queued() == []

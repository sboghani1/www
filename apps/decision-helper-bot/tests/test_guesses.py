import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from decision_helper.guesses import format_guess_stats, moved_toward, next_guess_check
from decision_helper.models import timestamp
from test_bait import Chat, bait_bot, buttons, nba_slate, tap


def sent_bot(bot):
    counter = {"id": 500}

    async def send_message(chat_id, text, reply_markup=None):
        counter["id"] += 1
        return SimpleNamespace(message_id=counter["id"], text=text, reply_markup=reply_markup)

    bot._bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message), edit_message_text=AsyncMock())
    return bot._bot


def force_due(bot):
    with bot.store.connect() as connection:
        connection.execute("UPDATE line_watch SET next_check_at='2000-01-01T00:00:00Z' WHERE next_check_at IS NOT NULL")
        connection.commit()


def test_guess_schedule_ends_with_the_last_chance_30_minutes_before_tip() -> None:
    tip = datetime(2026, 11, 29, 1, 0, tzinfo=UTC)
    checks, now = [], tip - timedelta(hours=8, minutes=1)
    while (due := next_guess_check(timestamp(tip), now)) is not None:
        checks.append(tip - due)
        now = due
    assert checks == [timedelta(hours=7), timedelta(hours=4), timedelta(hours=3), timedelta(hours=2),
                      timedelta(hours=1), timedelta(minutes=30)]
    assert moved_toward(-5.5, -7) == "toward" and moved_toward(-5.5, -4) == "away"


def test_unbaited_reveal_asks_which_way_the_line_moved_then_offers_a_last_chance(tmp_path: Path, monkeypatch) -> None:
    import decision_helper.bot as bot_module

    now = datetime.now(UTC)
    clock = {"now": now}
    monkeypatch.setattr(bot_module, "utc_now", lambda: clock["now"])
    bot = bait_bot(tmp_path, now + timedelta(hours=5))  # tip in 6 hours
    bot._guesses_backfilled = True
    sent = sent_bot(bot)
    chat = Chat()
    tap(bot, bot.bait_board_show, "baitshowb:nba-a", chat)  # saw Celtics -5.5
    watch = {row["event_id"] for row in bot.guesses.due(now + timedelta(days=1))}
    assert "nba-a" in watch

    # The line moves: Bell asks before showing the number.
    bot.lines.events = nba_slate(now + timedelta(hours=5), celtics_spread=-7)
    bot.espn.started = list(bot.lines.events)
    force_due(bot)
    asyncio.run(bot.check_line_guesses())
    first = sent.send_message.await_args
    assert "🔮 Line moved: Boston Celtics @ Los Angeles Lakers" in first.args[1]
    assert "You last saw Celtics -5.5. Which way did it move?" in first.args[1] and "-7" not in first.args[1]
    old_buttons = buttons(first.kwargs["reply_markup"])
    assert set(old_buttons) == {"🔼 Toward Celtics", "🔽 Toward Lakers"}

    # It moves again before an answer: the newer question replaces the old.
    bot.lines.events = nba_slate(now + timedelta(hours=5), celtics_spread=-4.5)
    bot.espn.started = list(bot.lines.events)
    force_due(bot)
    asyncio.run(bot.check_line_guesses())
    assert sent.edit_message_text.await_args.kwargs["message_id"] == 501
    query = tap(bot, bot.guess_answer, old_buttons["🔼 Toward Celtics"], chat)
    assert "answer the newer" in query.answer.await_args.args[0]

    newer = buttons(sent.send_message.await_args.kwargs["reply_markup"])
    query = tap(bot, bot.guess_answer, newer["🔼 Toward Celtics"], chat)
    text = query.edit_message_text.await_args.args[0]
    assert "you guessed toward Celtics, ❌ wrong. Celtics -5.5 → -4.5 (toward Lakers)." in text
    answered = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
    assert answered["Celtics -4.5"] == "baitre:a:-4.5:nba-a" and answered["Lakers +4.5"] == "baitre:h:4.5:nba-a"
    # Tapping an answered question again re-shows the result (the first edit
    # may have failed) without changing the answer.
    query = tap(bot, bot.guess_answer, newer["🔽 Toward Lakers"], chat)
    assert "you guessed toward Celtics, ❌ wrong." in query.edit_message_text.await_args.args[0]

    # A misclick can be switched once; it's flagged in the record.
    fix = answered["↩️ Misclick: I meant toward Lakers"]
    query = tap(bot, bot.guess_fix, fix, chat)
    text = query.edit_message_text.await_args.args[0]
    assert "you guessed toward Lakers, ✅ right. Celtics -5.5 → -4.5 (toward Lakers). (switched: misclick)" in text
    assert not any(label.startswith("↩️") for label in buttons(query.edit_message_text.await_args.kwargs["reply_markup"]))
    query = tap(bot, bot.guess_fix, fix, chat)
    assert "once, within 30 minutes" in query.answer.await_args.args[0]

    # No move since the answer: no new question.
    count = sent.send_message.await_count
    force_due(bot)
    asyncio.run(bot.check_line_guesses())
    assert sent.send_message.await_count == count

    # 25 minutes before tip: the last chance, with the guess record.
    clock["now"] = now + timedelta(hours=5, minutes=35)
    force_due(bot)
    asyncio.run(bot.check_line_guesses())
    last = sent.send_message.await_args
    assert last.args[1].startswith("⏳ Last chance: Boston Celtics @ Los Angeles Lakers tips at")
    assert "You first saw Celtics -5.5; now Celtics -4.5. Your change guesses here: 1 of 1 right." in last.args[1]
    assert buttons(last.kwargs["reply_markup"]) == {"Celtics -4.5": "baitre:a:-4.5:nba-a", "Lakers +4.5": "baitre:h:4.5:nba-a"}
    force_due(bot)
    asyncio.run(bot.check_line_guesses())
    assert sent.send_message.await_args is last  # once

    stats = "\n".join(format_guess_stats(bot.guesses.all()))
    assert "• all: 1-0 (100% right), 1 switched as misclicks" in stats
    assert "• when the line moved toward the underdog: 1-0" in stats


def test_baiting_a_watched_game_stops_the_questions(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now + timedelta(hours=5))
    bot._guesses_backfilled = True
    sent = sent_bot(bot)
    chat = Chat()
    tap(bot, bot.bait_board_show, "baitshowb:nba-a", chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    bot.lines.events = nba_slate(now + timedelta(hours=5), celtics_spread=-8)
    bot.espn.started = list(bot.lines.events)
    force_due(bot)
    asyncio.run(bot.check_line_guesses())
    sent.send_message.assert_not_awaited()
    assert "nba-a" not in bot.guesses.watched()


def test_games_revealed_before_the_feature_start_from_the_line_at_the_reveal(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now + timedelta(hours=5))
    sent_bot(bot)
    revealed_at = now - timedelta(hours=2)
    bot.baits.mark_revealed(nba_slate(now + timedelta(hours=5))[0], revealed_at)
    bot.lines.historic = nba_slate(now + timedelta(hours=5), celtics_spread=-6)  # line at the reveal
    bot.lines.events = nba_slate(now + timedelta(hours=5), celtics_spread=-6)
    bot.espn.started = list(bot.lines.events)
    asyncio.run(bot.check_line_guesses())
    with bot.store.connect() as connection:
        row = connection.execute("SELECT team, seen_line FROM line_watch WHERE event_id='nba-a'").fetchone()
    assert (row["team"], row["seen_line"]) == ("Boston Celtics", -6)


def test_half_point_moves_are_not_asked_about(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now + timedelta(hours=5))
    bot._guesses_backfilled = True
    sent = sent_bot(bot)
    chat = Chat()
    tap(bot, bot.bait_board_show, "baitshowb:nba-a", chat)  # saw Celtics -5.5
    for spread in (-6, -5):  # half a point either way
        bot.lines.events = nba_slate(now + timedelta(hours=5), celtics_spread=spread)
        bot.espn.started = list(bot.lines.events)
        force_due(bot)
        asyncio.run(bot.check_line_guesses())
    sent.send_message.assert_not_awaited()
    bot.lines.events = nba_slate(now + timedelta(hours=5), celtics_spread=-6.5)  # a full point
    bot.espn.started = list(bot.lines.events)
    force_due(bot)
    asyncio.run(bot.check_line_guesses())
    assert "You last saw Celtics -5.5." in sent.send_message.await_args.args[1]


def test_a_telegram_error_acknowledging_the_tap_still_shows_the_result(tmp_path: Path) -> None:
    from telegram.error import NetworkError

    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now + timedelta(hours=5))
    bot._guesses_backfilled = True
    sent = sent_bot(bot)
    chat = Chat()
    tap(bot, bot.bait_board_show, "baitshowb:nba-a", chat)
    bot.lines.events = nba_slate(now + timedelta(hours=5), celtics_spread=-7)
    bot.espn.started = list(bot.lines.events)
    force_due(bot)
    asyncio.run(bot.check_line_guesses())
    toward = buttons(sent.send_message.await_args.kwargs["reply_markup"])["🔼 Toward Celtics"]

    query = SimpleNamespace(
        data=toward,
        answer=AsyncMock(side_effect=NetworkError("httpx.ConnectError: ")),
        edit_message_text=AsyncMock(),
        message=chat,
    )
    asyncio.run(bot.guess_answer(SimpleNamespace(callback_query=query), SimpleNamespace()))
    assert "you guessed toward Celtics, ✅ right." in query.edit_message_text.await_args.args[0]

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from decision_helper.bait import format_bait_stats
from decision_helper.bot import EASTERN
from decision_helper.models import FinalGame, MarketEvent, MarketQuote, timestamp
from decision_helper.models import parse_timestamp as parse_ts
from helpers import make_events
from test_bot import make_bot


def nba_slate(now: datetime, *, celtics_spread: float = -5.5) -> list[MarketEvent]:
    start = timestamp(now + timedelta(hours=1))
    return [
        MarketEvent(
            id="nba-a",
            sport="nba",
            commence_time=start,
            away_team="Boston Celtics",
            home_team="Los Angeles Lakers",
            markets={
                "spread:Boston Celtics": MarketQuote(celtics_spread, -110, 1),
                "spread:Los Angeles Lakers": MarketQuote(-celtics_spread, -110, 1),
                "winner:Boston Celtics": MarketQuote(None, -220, 1),
                "winner:Los Angeles Lakers": MarketQuote(None, 180, 1),
                "total:Over": MarketQuote(228.5, -110, 1),
                "total:Under": MarketQuote(228.5, -110, 1),
            },
        ),
        MarketEvent(
            id="nba-b",
            sport="nba",
            commence_time=start,
            away_team="Utah Jazz",
            home_team="Denver Nuggets",
            markets={
                "winner:Utah Jazz": MarketQuote(None, 105, 1),
                "winner:Denver Nuggets": MarketQuote(None, -125, 1),
            },
        ),
    ]


def bait_bot(tmp_path: Path, now: datetime):
    events = nba_slate(now) + [make_events(now - timedelta(days=2) + timedelta(hours=1))[0]]
    bot = make_bot(tmp_path, events)
    bot.baits.initialize()
    bot.espn.started = list(events)
    return bot


class Chat:
    """Bell's outgoing messages, each with an id replies can point to."""

    def __init__(self) -> None:
        self.sent: list[SimpleNamespace] = []

    async def reply_text(self, text, reply_markup=None):
        message = SimpleNamespace(
            message_id=100 + len(self.sent), text=text, reply_markup=reply_markup
        )
        self.sent.append(message)
        return message


def buttons(markup) -> dict[str, str]:
    return {button.text: button.callback_data for row in markup.inline_keyboard for button in row}


def tap(bot, handler, data: str, chat: Chat):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
        message=chat,
    )
    tasks = []
    context = SimpleNamespace(application=SimpleNamespace(create_task=lambda coro: tasks.append(asyncio.ensure_future(coro))))

    async def scenario():
        await handler(SimpleNamespace(callback_query=query), context)
        await asyncio.gather(*tasks)

    asyncio.run(scenario())
    return query


def reveal_all(bot, chat: Chat) -> None:
    """Tap 👀 Reveal all on the board (lines start hidden)."""
    tap(bot, bot.bait_board_show, "baitshowb:*", chat)


def show_board(bot, chat: Chat):
    asyncio.run(bot.bait_board(SimpleNamespace(message=chat), SimpleNamespace()))
    return chat.sent[-1]


def text_reply(bot, text: str, reply_to: int):
    message = SimpleNamespace(
        message_id=900 + reply_to,
        text=text,
        reply_to_message=SimpleNamespace(message_id=reply_to),
        reply_text=AsyncMock(),
    )
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=1), message=message)
    context = SimpleNamespace(application=SimpleNamespace(create_task=lambda coro: coro.close()))
    asyncio.run(bot.receive_text(update, context))
    return message


def test_board_shows_nba_sides_and_a_tap_logs_the_bait(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()

    reveal_all(bot, chat)
    board = show_board(bot, chat)
    assert "Boston Celtics @ Los Angeles Lakers: Celtics -5.5 / Lakers +5.5, o/u 228.5" in board.text
    assert "Utah Jazz @ Denver Nuggets: Jazz ML / Nuggets ML" in board.text
    assert "Bills" not in board.text
    assert buttons(board.reply_markup) == {
        "Celtics -5.5": "bait:a:-5.5:nba-a",
        "Lakers +5.5": "bait:h:5.5:nba-a",
        "Jazz ML": "bait:a:ml:nba-b",
        "Nuggets ML": "bait:h:ml:nba-b",
    }

    query = tap(bot, bot.bait_take, "bait:h:5.5:nba-a", chat)
    # The board is redrawn: the baited game now offers a latest-line check.
    board_text = query.edit_message_text.await_args.args[0]
    board_buttons = buttons(query.edit_message_text.await_args.kwargs["reply_markup"])
    assert "· 🎣 Lakers +5.5 (-110)" in board_text
    assert board_buttons["🔄 Latest line: Celtics @ Lakers"] == "baitline:nba-a"
    assert "Lakers +5.5" not in board_buttons
    confirmation = chat.sent[-1]
    assert confirmation.text.startswith("🎣 Taking the bait: Lakers +5.5 (-110) @ Bovada")
    assert "reply to this message with a reason" in confirmation.text

    # A moneyline-only game is a pick'em.
    tap(bot, bot.bait_take, "bait:a:ml:nba-b", chat)
    jazz = bot.baits.latest("nba-b")
    assert (jazz["pick_type"], jazz["line"], jazz["price"]) == ("winner", None, 105)

    lakers = bot.baits.latest("nba-a")
    assert (lakers["selection"], lakers["line"], lakers["price"], lakers["ordinal"]) == (
        "Los Angeles Lakers", 5.5, -110, 1)
    assert json.loads(lakers["lines_json"])["away_moneyline"] == -220

    # Tapping the same side again doesn't double-count it.
    tap(bot, bot.bait_take, "bait:h:5.5:nba-a", chat)
    assert chat.sent[-1].text.startswith("Already logged")
    assert len(bot.baits.game_history("nba-a")) == 1


def test_tags_and_text_or_voice_replies_become_reasons_not_notes(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    confirmation = chat.sent[-1]

    query = tap(bot, bot.bait_tag, buttons(confirmation.reply_markup)["⭐ Better stars"], chat)
    edited = query.edit_message_text.await_args
    assert "Tags: ⭐ Better stars" in edited.args[0]
    assert "✅ ⭐ Better stars" in buttons(edited.kwargs["reply_markup"])

    message = text_reply(bot, "Tatum looked unstoppable last night", confirmation.message_id)
    assert "Reason saved for Celtics -5.5" in message.reply_text.await_args.args[0]

    tap(bot, bot.bait_why, buttons(confirmation.reply_markup)["✍️ Add a reason"], chat)
    prompt = chat.sent[-1]
    assert prompt.text.startswith("✍️ Why does Celtics -5.5 (-110) look so tempting?")
    text_reply(bot, "Lakers on a back-to-back", prompt.message_id)

    async def download_to_drive(custom_path):
        Path(custom_path).write_bytes(b"OggS-fake-voice")

    voice = SimpleNamespace(
        mime_type="audio/ogg", duration=3, file_size=15,
        get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download_to_drive)),
    )
    voice_message = SimpleNamespace(
        message_id=555, voice=voice, audio=None, document=None,
        reply_to_message=SimpleNamespace(message_id=confirmation.message_id),
        reply_text=AsyncMock(),
    )
    tasks = []
    context = SimpleNamespace(application=SimpleNamespace(create_task=lambda coro: tasks.append(asyncio.ensure_future(coro))))

    async def scenario():
        await bot.receive_audio(SimpleNamespace(effective_chat=SimpleNamespace(id=1), message=voice_message), context)
        await asyncio.gather(*tasks)

    asyncio.run(scenario())

    bait = bot.baits.latest("nba-a")
    assert json.loads(bait["tags_json"]) == ["star"]
    assert bait["reason"].split("\n") == [
        "Tatum looked unstoppable last night",
        "Lakers on a back-to-back",
        "Bills plus three, I'm 65 percent. Lean under. Celtics win, 70%.",
    ]
    # None of it became a parsed note, and the voice audio is not kept.
    assert bot.store.latest_entry() is None
    assert not any((bot.config.state_dir / "bait-audio").iterdir())


def test_latest_line_offers_another_bite_when_the_number_moves(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)

    tap(bot, bot.bait_latest, "baitline:nba-a", chat)
    assert "No change: still Celtics -5.5 (-110)" in chat.sent[-1].text

    bot.lines.events = nba_slate(now, celtics_spread=-7.5)
    tap(bot, bot.bait_latest, "baitline:nba-a", chat)
    latest = chat.sent[-1]
    assert "📈 Line moved: you took Celtics -5.5 (-110)" in latest.text
    assert "now Celtics -7.5 (-110)" in latest.text
    assert buttons(latest.reply_markup) == {
        "🎣 Celtics -7.5": "baitre:a:-7.5:nba-a",
        "🎣 Lakers +7.5": "baitre:h:7.5:nba-a",
        "🙅 Not tempted anymore": "baitpass:a:-7.5:nba-a",
    }

    query = tap(bot, bot.bait_take, "baitre:a:-7.5:nba-a", chat)
    query.edit_message_reply_markup.assert_awaited_with(reply_markup=None)
    assert chat.sent[-1].text.startswith(
        "🎣 Taking the bait: Celtics -7.5 (-110) @ Bovada (take #2, first was Celtics -5.5 (-110))"
    )

    bot.lines.events = nba_slate(now, celtics_spread=-9)
    tap(bot, bot.bait_latest, "baitline:nba-a", chat)
    tap(bot, bot.bait_take, buttons(chat.sent[-1].reply_markup)["🙅 Not tempted anymore"], chat)
    assert chat.sent[-1].text.startswith("🙅 Not tempted anymore: Celtics -9 (-110)")
    history = bot.baits.game_history("nba-a")
    assert [(row["action"], row["line"], row["ordinal"]) for row in history] == [
        ("take", -5.5, 1), ("take", -7.5, 2), ("pass", -9, 3)]
    assert history[1]["previous_id"] == history[0]["id"]


def test_bait_closes_at_tip_then_is_graded_and_summarized(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    tap(bot, bot.bait_tag, f"baittag:star:{bot.baits.latest('nba-a')['id']}", chat)
    bot.lines.events = nba_slate(now, celtics_spread=-7.5)
    tap(bot, bot.bait_take, "baitre:a:-7.5:nba-a", chat)
    tap(bot, bot.bait_take, "bait:h:ml:nba-b", chat)

    # Tip-off: no more bait on the game.
    with bot.store.connect() as connection:
        connection.execute(
            "UPDATE baits SET commence_time=?, next_result_check_at=?",
            (timestamp(now - timedelta(hours=3)), timestamp(now - timedelta(minutes=1))),
        )
        connection.commit()
    tipped = nba_slate(now - timedelta(hours=4), celtics_spread=-8)
    bot.lines.events = tipped
    bot.espn.started = tipped
    query = tap(bot, bot.bait_latest, "baitline:nba-a", chat)
    assert "tipped off" in query.answer.await_args.args[0]

    bot.espn.finals = [
        FinalGame("1", "nba", timestamp(now - timedelta(hours=3)), "Boston Celtics", "Los Angeles Lakers", 110, 104),
        FinalGame("2", "nba", timestamp(now - timedelta(hours=3)), "Utah Jazz", "Denver Nuggets", 99, 120),
    ]
    asyncio.run(bot.sync_baits())

    rows = {(row["event_id"], row["ordinal"]): row for row in bot.baits.all()}
    assert rows[("nba-a", 1)]["result"] == "win"  # won by 6 at -5.5
    assert rows[("nba-a", 2)]["result"] == "loss"  # chased -7.5
    assert rows[("nba-a", 1)]["closing_line"] == -8
    assert rows[("nba-b", 1)]["result"] == "win"

    report = format_bait_stats(bot.baits.all(), EASTERN)
    assert "🎣 Bait report: 3 take(s), 0 waiting on a result" in report
    assert "• all takes: 2-1 (67%)" in report
    assert "• final take per game: 1-1 (50%)" in report
    assert "• re-take, chased a worse number: 0-1 (0%)" in report
    assert "• favorite 3.5-6.5: 1-0 (100%)" in report
    assert "• moneyline only: 1-0 (100%)" in report
    assert "• market moved toward your side: 1-1 (50%)" in report
    assert "• ⭐ Better stars: 1-0 (100%)" in report
    assert "❌" in report and "[re-take]" in report
    assert "|" not in report  # Telegram-friendly bullets, no tables


def test_check_schedule_is_every_3h_then_hourly_then_15_minutes_before_tip() -> None:
    from decision_helper.bait import next_check

    tip = datetime(2026, 11, 10, 0, 30, tzinfo=UTC)
    checks = []
    now = tip - timedelta(hours=12, minutes=5)
    while (due := next_check(timestamp(tip), now)) is not None:
        checks.append(tip - due)
        now = due
    assert checks == [
        timedelta(hours=10), timedelta(hours=7), timedelta(hours=4), timedelta(hours=3),
        timedelta(hours=2), timedelta(hours=1), timedelta(minutes=15),
    ]


def test_scheduled_checks_alert_on_a_full_point_move_since_you_last_saw_it(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    bot._bot = SimpleNamespace(send_message=AsyncMock())
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    tap(bot, bot.bait_take, "bait:a:ml:nba-b", chat)
    watch = bot.baits.watch("nba-a")
    # Baited an hour before tip: the next check is 15 minutes before.
    assert parse_ts(watch["next_check_at"]) == parse_ts(bot.baits.latest("nba-a")["commence_time"]) - timedelta(minutes=15)

    def run_check(spread):
        bot.lines.events = nba_slate(now, celtics_spread=spread)
        with bot.store.connect() as connection:
            connection.execute("UPDATE bait_watch SET next_check_at=?", (timestamp(now - timedelta(minutes=1)),))
            connection.commit()
        asyncio.run(bot.check_baited_lines())

    run_check(-6)  # half a point: no alert
    bot._bot.send_message.assert_not_awaited()
    run_check(-6.5)  # a full point: asked as a guess, the new number hidden
    chat_id, text = bot._bot.send_message.await_args.args
    assert chat_id == 1
    assert "before tip: your bait's line moved" in text
    assert "You took Celtics -5.5 (-110) at " in text and text.endswith("Which way did it move?")
    assert "-6.5" not in text
    assert buttons(bot._bot.send_message.await_args.kwargs["reply_markup"]).keys() == {"🔼 Toward Celtics", "🔽 Toward Lakers"}
    assert bot.baits.watch("nba-a")["alert_line"] == -6.5
    run_check(-7)  # half a point past the alert: no repeat
    assert bot._bot.send_message.await_count == 1
    run_check(-7.5)  # moved again before an answer: graded from -5.5, the number you saw
    assert bot._bot.send_message.await_count == 2
    question = bot._bot.send_message.await_args
    assert "Last you saw" not in question.args[1]
    query = tap(bot, bot.guess_answer, buttons(question.kwargs["reply_markup"])["🔼 Toward Celtics"], chat)
    result = query.edit_message_text.await_args
    assert "you guessed toward Celtics, ✅ right. Celtics -5.5 → -7.5 (toward Celtics)." in result.args[0]
    assert "Still tempting?" in result.args[0]
    after = buttons(result.kwargs["reply_markup"])
    assert {"🎣 Celtics -7.5", "🎣 Lakers +7.5", "🙅 Not tempted anymore"} <= after.keys()
    with bot.store.connect() as connection:
        stored = connection.execute("SELECT source, prev_line, new_line, guess, correct FROM spread_guesses WHERE status='answered'").fetchall()
    assert [tuple(row) for row in stored] == [("bait", -5.5, -7.5, "toward", 1)]
    # Taking the bait again makes its number the new baseline.
    tap(bot, bot.bait_take, "baitre:a:-7.5:nba-a", chat)
    assert bot.baits.watch("nba-a")["alert_line"] is None
    run_check(-8)
    assert bot._bot.send_message.await_count == 2
    # The moneyline-only game stays quiet until a real spread appears.
    assert bot.baits.watch("nba-b")["next_check_at"] is not None


def test_existing_baits_get_a_check_schedule(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    with bot.store.connect() as connection:
        connection.execute("DELETE FROM bait_watch")
        connection.commit()
    bot.baits.initialize()
    assert bot.baits.watch("nba-a")["next_check_at"] is not None


def write_picker_picks(bot, now: datetime, picks: list[dict], covered: list[str]) -> None:
    day = parse_ts(timestamp(now + timedelta(hours=1))).astimezone(EASTERN).date().isoformat()
    bot.config.picker_picks_path.write_text(json.dumps({
        "sport": "nba",
        "picks": picks,
        "coverage": [
            {"picker_name": name, "valid_from_date": day, "valid_through_date": day}
            for name in covered
        ],
    }))


def side_pick(picker: str, direction: str, line: float | None, event_id: str = "nba-a") -> dict:
    return {
        "picker_name": picker, "event_id": event_id, "market_family": "game_side",
        "contract_type": "spread", "direction": direction, "line": line,
        "opinion_status": "active", "condition_text": None,
    }


def test_trapp_and_cowboy_show_after_the_first_pick_and_follow_up(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    bot._bot = SimpleNamespace(send_message=AsyncMock())
    chat = Chat()
    board = show_board(bot, chat)
    assert "Trapp" not in board.text  # nothing shown before your pick

    # No parsed show yet: the confirmation says so, and no follow-up fires.
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    assert "⏳ Trapp: that day's show isn't parsed yet" in chat.sent[-1].text
    asyncio.run(bot.check_picker_updates())
    bot._bot.send_message.assert_not_awaited()

    # The show lands: Trapp is against you, Cowboy only has a total.
    write_picker_picks(
        bot, now,
        [
            side_pick("Craig Trapp", "Los Angeles Lakers", 5.5),
            {**side_pick("Indian Cowboy", "Under", 228.5), "market_family": "game_total", "contract_type": "total"},
        ],
        ["Craig Trapp", "Indian Cowboy"],
    )
    asyncio.run(bot.check_picker_updates())
    _, text = bot._bot.send_message.await_args.args
    assert "👥 Picks update: Boston Celtics @ Los Angeles Lakers" in text
    assert "You took Celtics -5.5 (-110)" in text
    assert "⚔️ Trapp: Lakers +5.5, opposite side" in text
    assert "➖ Cowboy: no side pick (total: Under 228.5)" in text
    asyncio.run(bot.check_picker_updates())
    assert bot._bot.send_message.await_count == 1  # once per change

    # Later screens carry it too.
    tap(bot, bot.bait_latest, "baitline:nba-a", chat)
    assert "⚔️ Trapp: Lakers +5.5, opposite side" in chat.sent[-1].text
    # Switching to Trapp's side makes it the same side, and the
    # confirmation already shows it, so no extra follow-up.
    tap(bot, bot.bait_take, "baitre:h:5.5:nba-a", chat)
    assert "🤝 Trapp: Lakers +5.5, same side as you" in chat.sent[-1].text
    asyncio.run(bot.check_picker_updates())
    assert bot._bot.send_message.await_count == 1


def test_existing_bait_gets_picks_once_they_exist(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    bot._bot = SimpleNamespace(send_message=AsyncMock())
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    # A bait from before this feature has no stored summary.
    with bot.store.connect() as connection:
        connection.execute("UPDATE bait_watch SET picker_signature=NULL")
        connection.commit()
    write_picker_picks(bot, now, [side_pick("Indian Cowboy", "Boston Celtics", -5.5)], ["Indian Cowboy"])
    asyncio.run(bot.check_picker_updates())
    _, text = bot._bot.send_message.await_args.args
    assert "🤝 Cowboy: Celtics -5.5, same side as you" in text
    assert "⏳ Trapp: that day's show isn't parsed yet" in text


def test_bait_stats_split_final_positions_by_picker(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:h:5.5:nba-a", chat)  # first look Lakers
    bot.lines.events = nba_slate(now, celtics_spread=-7.5)
    tap(bot, bot.bait_take, "baitre:a:-7.5:nba-a", chat)  # final position Celtics
    tap(bot, bot.bait_take, "bait:h:ml:nba-b", chat)
    write_picker_picks(
        bot, now,
        [
            side_pick("Craig Trapp", "Boston Celtics", -6.5),
            side_pick("Indian Cowboy", "Los Angeles Lakers", 6.5),
            side_pick("Craig Trapp", "Denver Nuggets", None, "nba-b"),
            side_pick("Indian Cowboy", "Denver Nuggets", None, "nba-b"),
        ],
        ["Craig Trapp", "Indian Cowboy"],
    )
    with bot.store.connect() as connection:
        connection.execute(
            "UPDATE baits SET status='final', result=CASE WHEN event_id='nba-a' AND ordinal=2 THEN 'win' "
            "WHEN event_id='nba-a' THEN 'loss' ELSE 'loss' END"
        )
        connection.commit()
    report = format_bait_stats(bot.baits.all(), EASTERN, bot.pickers)
    assert "vs Trapp & Cowboy (your final position per game)" in report
    assert "• Trapp same side as you: 1-1 (50%)" in report
    assert "• Cowboy opposite side: 1-0 (100%)" in report
    assert "• Cowboy same side as you: 0-1 (0%)" in report
    assert "• split: 1-0 (100%)" in report
    assert "• both with you: 0-1 (0%)" in report


def test_board_shows_tomorrow_and_games_without_a_line_have_no_buttons(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo("America/New_York")
    # Noon ET, so "today" and "tomorrow" are unambiguous.
    noon = datetime.now(eastern).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(UTC)
    today = nba_slate(noon)
    tomorrow_priced = MarketEvent(**{**today[0].__dict__, "id": "nba-t1", "commence_time": timestamp(noon + timedelta(days=1, hours=7)),
                                     "away_team": "Miami Heat", "home_team": "Utah Jazz",
                                     "markets": {"spread:Miami Heat": MarketQuote(-3, -110, 1), "spread:Utah Jazz": MarketQuote(3, -110, 1)}})
    tomorrow_unpriced = MarketEvent(**{**today[0].__dict__, "id": "nba-t2", "commence_time": timestamp(noon + timedelta(days=1, hours=8)),
                                       "away_team": "Orlando Magic", "home_team": "Sacramento Kings", "markets": {}})
    events = today + [tomorrow_priced, tomorrow_unpriced]
    # Bovada hasn't posted the unpriced game: ESPN lists it, the sheet doesn't.
    bot = make_bot(tmp_path, today + [tomorrow_priced])
    bot.baits.initialize()
    bot.espn.started = list(events)
    import decision_helper.bot as bot_module
    original = bot_module.utc_now
    bot_module.utc_now = lambda: noon
    try:
        chat = Chat()
        reveal_all(bot, chat)
        board = show_board(bot, chat)
    finally:
        bot_module.utc_now = original
    text = board.text
    assert text.index("Today, ") < text.index("Celtics -5.5") < text.index("Tomorrow, ") < text.index("Heat -3 / Jazz +3")
    assert "Orlando Magic @ Sacramento Kings: no line yet" in text
    labels = buttons(board.reply_markup)
    assert "Heat -3" in labels and not any("Magic" in label or "Kings" in label for label in labels)


def test_latest_line_when_the_game_is_off_the_board(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    pulled = nba_slate(now)
    pulled[0] = MarketEvent(**{**pulled[0].__dict__, "markets": {}})
    bot.lines.events = pulled
    bot.espn.started = pulled
    tap(bot, bot.bait_latest, "baitline:nba-a", chat)
    assert "⏸ Off the board right now" in chat.sent[-1].text
    assert buttons(chat.sent[-1].reply_markup) == {"🔄 Check again": "baitline:nba-a"}


def test_undo_and_repick_removes_only_the_latest_bait_and_offers_the_sides_again(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    first = chat.sent[-1]
    bot.lines.events = nba_slate(now, celtics_spread=-7.5)
    tap(bot, bot.bait_take, "baitre:a:-7.5:nba-a", chat)  # meant the Lakers
    mistake = chat.sent[-1]
    assert buttons(mistake.reply_markup)["↩️ Undo & re-pick"].startswith("baitundo:")

    # An earlier bait can't be undone once a later one follows it.
    query = tap(bot, bot.bait_undo, buttons(first.reply_markup)["↩️ Undo & re-pick"], chat)
    assert "Only your latest bait" in query.answer.await_args.args[0]

    query = tap(bot, bot.bait_undo, buttons(mistake.reply_markup)["↩️ Undo & re-pick"], chat)
    assert query.edit_message_text.await_args.args[0].startswith("↩️ Removed: Celtics -7.5 (-110)")
    assert [row["line"] for row in bot.baits.game_history("nba-a")] == [-5.5]
    again = chat.sent[-1]
    assert "you took Celtics -5.5 (-110)" in again.text and "now Celtics -7.5 (-110)" in again.text
    assert buttons(again.reply_markup)["🎣 Lakers +7.5"] == "baitre:h:7.5:nba-a"
    tap(bot, bot.bait_take, "baitre:h:7.5:nba-a", chat)
    assert [(row["selection"], row["line"], row["ordinal"]) for row in bot.baits.game_history("nba-a")] == [
        ("Boston Celtics", -5.5, 1), ("Los Angeles Lakers", 7.5, 2)]

    # Undoing a game's only bait offers its sides fresh and drops its checks.
    tap(bot, bot.bait_take, "bait:a:ml:nba-b", chat)
    only = chat.sent[-1]
    tap(bot, bot.bait_undo, buttons(only.reply_markup)["↩️ Undo & re-pick"], chat)
    assert bot.baits.game_history("nba-b") == [] and bot.baits.watch("nba-b") is None
    assert buttons(chat.sent[-1].reply_markup) == {"Jazz ML": "baitre:a:ml:nba-b", "Nuggets ML": "baitre:h:ml:nba-b"}
    query = tap(bot, bot.bait_undo, buttons(only.reply_markup)["↩️ Undo & re-pick"], chat)
    assert query.answer.await_args.args[0] == "Already removed."


def test_quiet_hours_hold_line_alerts_for_one_morning_catchup(tmp_path: Path, monkeypatch) -> None:
    from zoneinfo import ZoneInfo

    import decision_helper.bot as bot_module

    pacific = ZoneInfo("America/Los_Angeles")
    morning = (datetime.now(pacific) + timedelta(days=1)).replace(hour=9, minute=5, second=0, microsecond=0)
    night = morning - timedelta(hours=8)  # 1:05 AM
    base = morning + timedelta(hours=6)  # tip 4:05 PM
    clock = {"now": night.astimezone(UTC)}
    monkeypatch.setattr(bot_module, "utc_now", lambda: clock["now"])
    bot = make_bot(tmp_path, nba_slate(base))
    bot.baits.initialize()
    bot.espn.started = nba_slate(base)
    bot.quiet_hours = True
    bot._bot = SimpleNamespace(send_message=AsyncMock())
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    bot.lines.events = nba_slate(base, celtics_spread=-7)
    bot.espn.started = list(bot.lines.events)
    bot.lines.snapshots = [
        ((night - timedelta(hours=3)).astimezone(UTC), nba_slate(base)[0]),
        ((night + timedelta(hours=1)).astimezone(UTC), nba_slate(base, celtics_spread=-6)[0]),
        ((night + timedelta(hours=5)).astimezone(UTC), nba_slate(base, celtics_spread=-7)[0]),
    ]
    with bot.store.connect() as connection:
        connection.execute("UPDATE bait_watch SET next_check_at='2000-01-01T00:00:00Z'")
        connection.commit()

    # At 1 AM nothing is sent and the baseline stays the tap.
    asyncio.run(bot.check_baited_lines())
    asyncio.run(bot.send_morning_catchup())
    bot._bot.send_message.assert_not_awaited()
    assert bot.baits.watch("nba-a")["alert_line"] is None

    clock["now"] = morning.astimezone(UTC)
    asyncio.run(bot.send_morning_catchup())
    asyncio.run(bot.send_morning_catchup())  # once a day
    assert bot._bot.send_message.await_count == 1
    _, text = bot._bot.send_message.await_args.args
    assert text.startswith("☀️ Overnight on your bait (11 PM–9 AM PT):")
    assert "📈 Boston Celtics @ Los Angeles Lakers: you took Celtics -5.5 (-110)" in text
    assert "overnight -5.5 → -6 → -7" in text and "now Celtics -7 (-110)" in text
    assert "Jazz" not in text  # the unbaited game isn't mentioned
    assert buttons(bot._bot.send_message.await_args.kwargs["reply_markup"]) == {
        "🎣 Celtics -7": "baitre:a:-7:nba-a",
        "🎣 Lakers +7": "baitre:h:7:nba-a",
        "🙅 Pass on Celtics -7": "baitpass:a:-7:nba-a",
    }
    assert bot.baits.watch("nba-a")["alert_line"] == -7


def test_tapping_one_game_in_a_multi_game_message_keeps_the_others() -> None:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    from decision_helper.bot import without_game

    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎣 Celtics -7", callback_data="baitre:a:-7:nba-a"),
         InlineKeyboardButton("🎣 Lakers +7", callback_data="baitre:h:7:nba-a")],
        [InlineKeyboardButton("🙅 Pass on Celtics -7", callback_data="baitpass:a:-7:nba-a")],
        [InlineKeyboardButton("🎣 Jazz +3", callback_data="baitre:a:3:nba-b")],
    ])
    remaining = without_game(markup, "nba-a")
    assert [[b.text for b in row] for row in remaining.inline_keyboard] == [["🎣 Jazz +3"]]
    assert without_game(remaining, "nba-b") is None


def test_new_tags_with_old_ones_mapped_or_kept_by_their_old_names(tmp_path: Path) -> None:
    from decision_helper.bait import BAIT_TAGS

    assert [label for _, label in BAIT_TAGS] == [
        "⭐ Better stars", "📏 Spread too big", "🤏 Spread too little", "🔥 Hot team",
        "🧊 Cold opponent", "👎 Bad opponent", "🏠 Strong at home", "🏚 Weak at home",
        "✈️ Strong on road", "🧳 Weak on road", "🩼 Opp. injury news", "💤 Rest advantage",
        "📅 Opp. sched. loss", "🔁 Bounce-back",
    ]
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    bait_id = bot.baits.latest("nba-a")["id"]
    with bot.store.connect() as connection:
        connection.execute("UPDATE baits SET tags_json=? WHERE id=?", (json.dumps(["cold", "spot"]), bait_id))
        connection.commit()
    bot.baits.initialize()  # "Opponent is bad" (cold) becomes Bad opponent
    assert json.loads(bot.baits.get(bait_id)["tags_json"]) == ["bad_opp", "spot"]
    # An old message's button still works and means the same tag.
    query = tap(bot, bot.bait_tag, f"baittag:cold:{bait_id}", chat)
    assert json.loads(bot.baits.get(bait_id)["tags_json"]) == ["spot"]
    assert "Tags: 🏠 Home/road spot (old)" in query.edit_message_text.await_args.args[0]
    assert "🏠 Home/road spot (old)" not in buttons(query.edit_message_text.await_args.kwargs["reply_markup"])


def test_an_alert_that_times_out_after_delivery_is_not_resent(tmp_path: Path) -> None:
    from telegram.error import TimedOut

    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    # Telegram delivered it but the reply timed out (2026-11-17: six copies).
    bot._bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimedOut()))
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    bot.lines.events = nba_slate(now, celtics_spread=-7)
    bot.espn.started = list(bot.lines.events)
    for _ in range(3):
        with bot.store.connect() as connection:
            connection.execute("UPDATE bait_watch SET next_check_at=?", (timestamp(now - timedelta(minutes=1)),))
            connection.commit()
        asyncio.run(bot.check_baited_lines())
    assert bot._bot.send_message.await_count == 1
    assert bot.baits.watch("nba-a")["alert_line"] == -7


def test_new_games_are_announced_once_after_the_slate_settles(tmp_path: Path, monkeypatch) -> None:
    import decision_helper.bot as bot_module

    now = datetime.now(UTC)
    clock = {"now": now}
    monkeypatch.setattr(bot_module, "utc_now", lambda: clock["now"])
    bot = bait_bot(tmp_path, now)
    bot._bot = SimpleNamespace(send_message=AsyncMock())

    def run(minutes_later):
        clock["now"] = now + timedelta(minutes=minutes_later)
        asyncio.run(bot.announce_new_bait())

    # First run: games already on the board are recorded, not announced.
    run(0)
    bot._bot.send_message.assert_not_awaited()

    # A new game gets a line; Bell waits for the slate to settle.
    new_game = MarketEvent(**{**nba_slate(now)[0].__dict__, "id": "nba-c", "away_team": "Miami Heat",
                              "home_team": "Utah Jazz",
                              "markets": {"spread:Miami Heat": MarketQuote(-4, -110, 1),
                                          "spread:Utah Jazz": MarketQuote(4, -110, 1)}})
    bot.lines.events = bot.lines.events + [new_game]
    bot.espn.started = list(bot.lines.events)
    run(5)
    run(10)
    bot._bot.send_message.assert_not_awaited()
    run(25)
    assert bot._bot.send_message.await_count == 1
    text, = bot._bot.send_message.await_args.args[1:]
    assert text.startswith("🆕 New NBA bait to consider (1 game). Think about each game, then tap 👀")
    assert "Miami Heat @ Utah Jazz: 🙈 line hidden" in text and "-4" not in text and "Celtics" not in text
    markup = bot._bot.send_message.await_args.kwargs["reply_markup"]
    assert buttons(markup) == {"👀 Heat @ Jazz": "baitshow:nba-c"}
    run(40)
    assert bot._bot.send_message.await_count == 1  # each game once

    # 👀 shows that game's line and sides in place, and records the reveal.
    query = SimpleNamespace(data="baitshow:nba-c", answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(reply_markup=markup))
    asyncio.run(bot.bait_show(SimpleNamespace(callback_query=query), SimpleNamespace()))
    edited = query.edit_message_text.await_args
    assert "Miami Heat @ Utah Jazz: Heat -4 / Jazz +4" in edited.args[0]
    assert buttons(edited.kwargs["reply_markup"]) == {"Heat -4": "baitre:a:-4:nba-c", "Jazz +4": "baitre:h:4:nba-c"}
    with bot.store.connect() as connection:
        assert connection.execute("SELECT revealed_at FROM bait_new_games WHERE event_id='nba-c'").fetchone()[0]


def test_new_games_skip_baited_games_and_wait_out_quiet_hours(tmp_path: Path, monkeypatch) -> None:
    import decision_helper.bot as bot_module

    now = datetime.now(UTC)
    clock = {"now": now}
    monkeypatch.setattr(bot_module, "utc_now", lambda: clock["now"])
    bot = bait_bot(tmp_path, now)
    bot._bot = SimpleNamespace(send_message=AsyncMock())
    with bot.store.connect() as connection:  # not the first run
        connection.execute("INSERT INTO bait_new_games (event_id, commence_time, book, first_seen_at, announced_at) "
                           "VALUES ('old', '2000-01-01T00:00Z', 'Bovada', '2000-01-01T00:00Z', '2000-01-01T00:00Z')")
        connection.commit()
    chat = Chat()
    show_board(bot, chat)
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)  # baited before any announcement
    bot.quiet_hours = True
    monkeypatch.setattr(bot_module, "in_quiet_hours", lambda when: when < now + timedelta(minutes=30))
    asyncio.run(bot.announce_new_bait())
    clock["now"] = now + timedelta(minutes=20)
    asyncio.run(bot.announce_new_bait())
    bot._bot.send_message.assert_not_awaited()  # held overnight
    clock["now"] = now + timedelta(minutes=31)
    asyncio.run(bot.announce_new_bait())
    text = bot._bot.send_message.await_args.args[1]
    assert "Utah Jazz @ Denver Nuggets" in text and "Celtics" not in text


def test_a_first_run_with_no_open_games_still_announces_the_next_slate(tmp_path: Path, monkeypatch) -> None:
    import decision_helper.bot as bot_module

    now = datetime.now(UTC)
    clock = {"now": now}
    monkeypatch.setattr(bot_module, "utc_now", lambda: clock["now"])
    bot = bait_bot(tmp_path, now)
    bot._bot = SimpleNamespace(send_message=AsyncMock())
    slate = bot.lines.events
    bot.lines.events, bot.espn.started = [], []  # nothing open (all baited or no games)
    asyncio.run(bot.announce_new_bait())
    bot.lines.events, bot.espn.started = slate, list(slate)
    clock["now"] = now + timedelta(minutes=10)
    asyncio.run(bot.announce_new_bait())
    clock["now"] = now + timedelta(minutes=30)
    asyncio.run(bot.announce_new_bait())
    assert "Boston Celtics @ Los Angeles Lakers" in bot._bot.send_message.await_args.args[1]


def test_revealing_one_game_keeps_the_others_hidden(tmp_path: Path) -> None:
    from decision_helper.bait import format_new_bait, new_bait_keyboard

    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    events = nba_slate(now)
    markup = new_bait_keyboard(events, set())
    query = SimpleNamespace(data="baitshow:nba-b", answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(reply_markup=markup))
    asyncio.run(bot.bait_show(SimpleNamespace(callback_query=query), SimpleNamespace()))
    text = query.edit_message_text.await_args.args[0]
    assert "Boston Celtics @ Los Angeles Lakers: 🙈 line hidden" in text
    assert "Utah Jazz @ Denver Nuggets: Jazz ML / Nuggets ML" in text
    assert buttons(query.edit_message_text.await_args.kwargs["reply_markup"]) == {
        "👀 Celtics @ Lakers": "baitshow:nba-a", "Jazz ML": "baitre:a:ml:nba-b", "Nuggets ML": "baitre:h:ml:nba-b"}


def test_bait_board_hides_unrevealed_lines_and_shares_reveals_with_announcements(tmp_path: Path) -> None:
    from decision_helper.bait import new_bait_keyboard

    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    board = show_board(bot, chat)
    assert "Boston Celtics @ Los Angeles Lakers: 🙈 line hidden" in board.text and "-5.5" not in board.text
    assert buttons(board.reply_markup) == {
        "👀 Celtics @ Lakers": "baitshowb:nba-a", "👀 Jazz @ Nuggets": "baitshowb:nba-b",
        "👀 Reveal all": "baitshowb:*"}

    # Revealing on a 🆕 message reveals it on /bait too.
    query = SimpleNamespace(data="baitshow:nba-a", answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(reply_markup=new_bait_keyboard(nba_slate(now), set())))
    asyncio.run(bot.bait_show(SimpleNamespace(callback_query=query), SimpleNamespace()))
    board = show_board(bot, chat)
    assert "Celtics -5.5 / Lakers +5.5" in board.text and "Utah Jazz @ Denver Nuggets: 🙈 line hidden" in board.text
    assert "👀 Reveal all" not in buttons(board.reply_markup)  # one hidden game left

    # And revealing on /bait redraws the board with that game's sides.
    query = tap(bot, bot.bait_board_show, "baitshowb:nba-b", chat)
    redrawn = query.edit_message_text.await_args
    assert "Utah Jazz @ Denver Nuggets: Jazz ML / Nuggets ML" in redrawn.args[0]
    assert buttons(redrawn.kwargs["reply_markup"])["Jazz ML"] == "bait:a:ml:nba-b"
    assert bot.baits.revealed_ids(["nba-a", "nba-b"]) == {"nba-a", "nba-b"}


def test_a_baited_game_never_shows_as_hidden(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    chat = Chat()
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)
    board = show_board(bot, chat)
    assert "· 🎣 Celtics -5.5 (-110)" in board.text and "Celtics -5.5 / Lakers +5.5" in board.text


def test_picker_side_shows_their_record_on_the_team_and_against_the_opponent(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    past = lambda days: timestamp(now - timedelta(days=days))

    def pick(event_id, away, home, team, line, when, contract="spread", family="game_side", status="active"):
        return {"picker_name": "Craig Trapp", "event_id": event_id, "away_team": away, "home_team": home,
                "direction": team, "line": line, "contract_type": contract, "market_family": family,
                "opinion_status": status, "commence_time_utc": when, "selection": f"{team} {line}"}

    picks = [
        pick("1", "Boston Celtics", "Miami Heat", "Boston Celtics", -3, past(5)),            # win on Celtics
        pick("2", "Boston Celtics", "Utah Jazz", "Boston Celtics", -8, past(4)),             # loss on Celtics
        pick("3", "Los Angeles Lakers", "Phoenix Suns", "Phoenix Suns", -2, past(3)),        # win against Lakers
        pick("4", "Chicago Bulls", "Los Angeles Lakers", "Chicago Bulls", None, past(2), contract="moneyline"),  # ML loss against Lakers
        pick("5", "Boston Celtics", "Orlando Magic", "Over", 220, past(2), family="game_total"),  # totals don't count
        pick("6", "Boston Celtics", "Detroit Pistons", "Boston Celtics", -4, past(1), status="conditional"),  # not graded
        pick("nba-a".removeprefix("espn-"), "Boston Celtics", "Los Angeles Lakers", "Boston Celtics", -5.5,
             nba_slate(now)[0].commence_time),
    ]
    (bot.config.state_dir / "picker-picks.json").write_text(json.dumps({
        "picks": picks,
        "coverage": [{"picker_name": "Craig Trapp", "valid_from_date": "2000-01-01", "valid_through_date": "2100-01-01"}],
    }))
    final = lambda event_id, away, home, a, h, days: FinalGame(event_id, "nba", past(days), away, home, a, h)
    bot.espn.finals = [
        final("1", "Boston Celtics", "Miami Heat", 110, 100, 5),
        final("2", "Boston Celtics", "Utah Jazz", 100, 95, 4),
        final("3", "Los Angeles Lakers", "Phoenix Suns", 100, 110, 3),
        final("4", "Chicago Bulls", "Los Angeles Lakers", 99, 101, 2),
        final("6", "Boston Celtics", "Detroit Pistons", 120, 100, 1),
    ]
    asyncio.run(bot.sync_picker_grades())
    assert bot.picker_records.record("Craig Trapp", team="Boston Celtics") == {"win": 1, "loss": 1}
    assert bot.picker_records.record("Craig Trapp", opponent="Los Angeles Lakers") == {"win": 1, "loss": 1}

    chat = Chat()
    tap(bot, bot.bait_take, "bait:h:5.5:nba-a", chat)  # Lakers +5.5; Trapp has Celtics -5.5
    text = chat.sent[-1].text
    assert "⚔️ Trapp: Celtics -5.5, opposite side" in text
    assert "   Trapp on Celtics: 1-1 · against Lakers: 1-1" in text


def test_bait_covers_two_days_out_and_skips_sheet_only_copies_unless_espn_failed(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo

    eastern = ZoneInfo("America/New_York")
    noon = datetime.now(eastern).replace(hour=12, minute=0, second=0, microsecond=0).astimezone(UTC)
    import decision_helper.bot as bot_module
    original = bot_module.utc_now
    bot_module.utc_now = lambda: noon
    try:
        saturday = MarketEvent(**{**nba_slate(noon)[0].__dict__, "id": "nba-sat",
                                  "commence_time": timestamp(noon + timedelta(days=2, hours=7))})
        sheet_only = MarketEvent(**{**nba_slate(noon)[1].__dict__, "id": "sheet-x",
                                    "away_team": "Miami Heat", "home_team": "Utah Jazz"})
        bot = make_bot(tmp_path, [saturday, sheet_only])
        bot.baits.initialize()
        bot.espn.started = [saturday]  # ESPN answers and doesn't list the sheet-only game
        events = asyncio.run(bot.bait_events())
        assert [event.id for event in events] == ["nba-sat"]
        chat = Chat()
        assert f"{(noon + timedelta(days=2)).astimezone(eastern):%A}, " in show_board(bot, chat).text

        async def failing(sport, date):
            raise RuntimeError("ESPN down")

        bot.espn.fetch_events = failing  # an outage: the sheet keeps games pickable
        assert {event.id for event in asyncio.run(bot.bait_events())} == {"nba-sat", "sheet-x"}
    finally:
        bot_module.utc_now = original


def test_a_pulled_spread_with_only_a_moneyline_up_is_not_a_move(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    bot = bait_bot(tmp_path, now)
    bot._bot = SimpleNamespace(send_message=AsyncMock())
    chat = Chat()
    tap(bot, bot.bait_take, "bait:a:-5.5:nba-a", chat)  # Celtics -5.5

    def run_check(markets):
        event = MarketEvent(**{**nba_slate(now)[0].__dict__, "markets": markets})
        bot.lines.events = [event, nba_slate(now)[1]]
        bot.espn.started = list(bot.lines.events)
        with bot.store.connect() as connection:
            connection.execute("UPDATE bait_watch SET next_check_at=?", (timestamp(now - timedelta(minutes=1)),))
            connection.commit()
        asyncio.run(bot.check_baited_lines())

    # Bovada pulls the spread but keeps the moneyline: no question.
    run_check({"winner:Boston Celtics": MarketQuote(None, -225, 1), "winner:Los Angeles Lakers": MarketQuote(None, 185, 1)})
    bot._bot.send_message.assert_not_awaited()
    # A pass while only the moneyline is up is labelled ML, not pk.
    tap(bot, bot.bait_latest, "baitline:nba-a", chat)
    assert "now Celtics ML (-225)" in chat.sent[-1].text
    tap(bot, bot.bait_take, buttons(chat.sent[-1].reply_markup)["🙅 Not tempted anymore"], chat)
    assert chat.sent[-1].text.startswith("🙅 Not tempted anymore: Celtics ML (-225)")
    # The spread returns half a point off the -5.5 you saw: still no question.
    run_check(nba_slate(now, celtics_spread=-6)[0].markets)
    bot._bot.send_message.assert_not_awaited()
    run_check(nba_slate(now, celtics_spread=-6.5)[0].markets)  # a full point from -5.5
    assert "You passed on Celtics ML (-225)" in bot._bot.send_message.await_args.args[1]
    assert "Last you saw: Celtics -5.5." in bot._bot.send_message.await_args.args[1]

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from pell import bot as bot_module
from pell.board import format_stats
from pell.bot import PellBot
from pell.config import Config
from pell.espn import Result
from pell.models import Game, profit
from pell.store import Store

NOW = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
EASTERN = ZoneInfo("America/New_York")


def games(now=NOW):
    return [
        Game("1", "Florida Panthers", "Philadelphia Flyers", now + timedelta(hours=7), -120, 100),
        Game("2", "Utah Mammoth", "Colorado Avalanche", now + timedelta(hours=9), 133, -155),
        Game("3", "Columbus Blue Jackets", "New York Rangers", now + timedelta(days=1), 110, -130),
    ]


class FakeBovada:
    def __init__(self):
        self.games = games()

    async def games_(self):
        return list(self.games)


class FakeEspn:
    def __init__(self, results):
        self.results_list = results
        self.days = []

    async def results(self, day):
        self.days.append(day)
        return self.results_list


@pytest.fixture
def pell(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "utc_now", lambda: NOW)
    feed = FakeBovada()
    bovada = SimpleNamespace(games=feed.games_, feed=feed)
    store = Store(tmp_path / "pell.db")
    store.initialize()
    config = Config("token", 1, "pell_bot", tmp_path)
    instance = PellBot(config, store, bovada=bovada, espn=FakeEspn([]))
    instance.feed = feed
    return instance


def make_query(data):
    replies = []
    message = SimpleNamespace(
        reply_text=AsyncMock(side_effect=lambda text, reply_markup=None: replies.append((text, reply_markup)))
    )
    query = SimpleNamespace(
        data=data,
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return query, replies


def run(handler, data):
    query, replies = make_query(data)
    asyncio.run(handler(SimpleNamespace(callback_query=query), SimpleNamespace()))
    return query, replies


def buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def board(pell):
    chat = SimpleNamespace(reply_text=AsyncMock())
    asyncio.run(pell.bait(SimpleNamespace(message=chat), SimpleNamespace()))
    text = chat.reply_text.call_args.args[0]
    return text, chat.reply_text.call_args.kwargs["reply_markup"]


def test_board_hides_every_line(pell):
    text, markup = board(pell)
    assert "-120" not in text and "+133" not in text
    assert text.count("🙈 line hidden") == 3
    assert "Today, Mon Dec 14" in text and "Tomorrow, Tue Dec 15" in text
    assert buttons(markup) == [
        ("👀 Panthers @ Flyers", "show:1"),
        ("👀 Mammoth @ Avalanche", "show:2"),
        ("👀 Blue Jackets @ Rangers", "show:3"),
        ("👀 Reveal all", "show:*"),
    ]


def test_reveal_shows_line_and_sides(pell):
    board(pell)
    query, _ = run(pell.show, "show:1")
    text = query.edit_message_text.call_args.args[0]
    markup = query.edit_message_text.call_args.kwargs["reply_markup"]
    assert "Florida Panthers @ Philadelphia Flyers: Panthers -120 / Flyers +100" in text
    assert text.count("🙈 line hidden") == 2
    assert buttons(markup)[:2] == [("Panthers -120", "pick:a:-120:1"), ("Flyers +100", "pick:h:100:1")]
    # Only two games stay hidden, so Reveal all is still offered.
    assert ("👀 Reveal all", "show:*") in buttons(markup)
    assert pell.store.revealed_ids() == {"1"}


def test_reveal_all(pell):
    board(pell)
    query, _ = run(pell.show, "show:*")
    text = query.edit_message_text.call_args.args[0]
    assert "🙈" not in text
    assert pell.store.revealed_ids() == {"1", "2", "3"}


def test_pick_logs_price_on_button_and_redraws(pell):
    board(pell)
    run(pell.show, "show:2")
    pell.feed.games[1] = Game("2", "Utah Mammoth", "Colorado Avalanche", NOW + timedelta(hours=9), 125, -145)
    pell._fetched_at = 0
    query, replies = run(pell.pick, "pick:a:133:2")
    pick = pell.store.picks_for(["2"])["2"]
    assert (pick["team"], pick["price"], pick["book_price"]) == ("Utah Mammoth", 133, 125)
    assert pick["revealed_at"] is not None
    text = query.edit_message_text.call_args.args[0]
    assert "🎣 Mammoth +133" in text
    markup = query.edit_message_text.call_args.kwargs["reply_markup"]
    assert all(not data.endswith(":2") for _, data in buttons(markup))
    confirmation, undo = replies[0]
    assert "Bait logged: Mammoth ML +133 @ Bovada" in confirmation
    assert "moved to +125" in confirmation
    assert buttons(undo) == [("↩️ Undo & re-pick", f"undo:{pick['id']}")]


def test_second_pick_on_same_game_is_refused(pell):
    board(pell)
    run(pell.show, "show:1")
    run(pell.pick, "pick:a:-120:1")
    query, replies = run(pell.pick, "pick:h:100:1")
    assert replies == []
    assert query.answer.call_args.kwargs.get("show_alert") is True
    assert pell.store.picks_for(["1"])["1"]["side"] == "a"


def test_undo_then_repick(pell):
    board(pell)
    run(pell.show, "show:1")
    _, replies = run(pell.pick, "pick:a:-120:1")
    pick_id = pell.store.picks_for(["1"])["1"]["id"]
    query, _ = run(pell.undo, f"undo:{pick_id}")
    assert pell.store.picks_for(["1"]) == {}
    text = query.edit_message_text.call_args.args[0]
    assert text.startswith("↩️ Removed Panthers -120")
    markup = query.edit_message_text.call_args.kwargs["reply_markup"]
    assert buttons(markup) == [("Panthers -120", "repick:a:-120:1"), ("Flyers +100", "repick:h:100:1")]
    query, replies = run(pell.pick, "repick:h:100:1")
    assert replies == []
    assert "Bait logged: Flyers ML +100" in query.edit_message_text.call_args.args[0]
    assert pell.store.picks_for(["1"])["1"]["team"] == "Philadelphia Flyers"


def test_started_or_pulled_game_cannot_be_picked(pell):
    board(pell)
    run(pell.show, "show:*")
    pell.feed.games = [g for g in pell.feed.games if g.id != "3"]
    pell._fetched_at = 0
    query, replies = run(pell.pick, "pick:a:110:3")
    assert replies == [] and pell.store.picks_for(["3"]) == {}
    assert "off the board" in query.edit_message_text.call_args.args[0]


def test_grading(pell, monkeypatch):
    board(pell)
    run(pell.show, "show:*")
    run(pell.pick, "pick:a:-120:1")
    run(pell.pick, "pick:a:133:2")
    later = NOW + timedelta(hours=12)
    monkeypatch.setattr(bot_module, "utc_now", lambda: later)
    pell.espn = FakeEspn(
        [
            Result("Florida Panthers", "Philadelphia Flyers", 3, 2, "final"),
            Result("Utah Mammoth", "Colorado Avalanche", 1, 4, "final"),
        ]
    )
    assert asyncio.run(pell.grade()) == 2
    picks = {p["event_id"]: p for p in pell.store.all_picks()}
    assert picks["1"]["result"] == "win" and picks["2"]["result"] == "loss"
    # Games on Dec 14 Eastern are looked up on that day's scoreboard.
    assert {str(day) for day in pell.espn.days} == {"2026-12-14"}
    stats = format_stats(pell.store.all_picks(), EASTERN)
    assert "• All: 1-1, -0.17u" in stats
    assert "• Small favorite (-101 to -150): 1-0, +0.83u" in stats
    assert "• Small dog (+100 to +150): 0-1, -1.00u" in stats
    assert "• Road team: 1-1" in stats


def test_profit():
    assert profit(-120, True) == pytest.approx(0.8333, abs=1e-3)
    assert profit(150, True) == 1.5
    assert profit(-300, False) == -1.0

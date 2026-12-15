import asyncio
import sqlite3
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
OWNER = 1
SAM = 2
STRANGER = 3


def games(now=NOW):
    return [
        Game("1", "Florida Panthers", "Philadelphia Flyers", now + timedelta(hours=7), -120, 100),
        Game("2", "Utah Mammoth", "Colorado Avalanche", now + timedelta(hours=9), 133, -155),
        Game("3", "Columbus Blue Jackets", "New York Rangers", now + timedelta(days=1), 110, -130),
    ]


class FakeBovada:
    def __init__(self):
        self.games = games()

    async def fetch(self):
        return list(self.games)


class FakeEspn:
    def __init__(self, results):
        self.results_list = results
        self.days = []

    async def results(self, day):
        self.days.append(day)
        return self.results_list


def person(user_id):
    names = {OWNER: ("Asce", "asce"), SAM: ("Sam", "sammy"), STRANGER: ("Eve", None)}
    first, username = names[user_id]
    return SimpleNamespace(id=user_id, first_name=first, username=username)


@pytest.fixture
def pell(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "utc_now", lambda: NOW)
    feed = FakeBovada()
    store = Store(tmp_path / "pell.db")
    store.initialize(OWNER, NOW)
    config = Config("token", OWNER, "puck_guesser_bot", tmp_path)
    instance = PellBot(config, store, bovada=SimpleNamespace(games=feed.fetch), espn=FakeEspn([]))
    instance.feed = feed
    return instance


def add_member(pell, user_id=SAM):
    code = pell.store.create_invite(OWNER, NOW)
    assert pell.store.redeem_invite(code, user_id, person(user_id).first_name, None, NOW) == OWNER


def update_for(user_id, **extra):
    return SimpleNamespace(
        effective_user=person(user_id),
        effective_chat=SimpleNamespace(type="private"),
        callback_query=None,
        message=None,
        **{k: v for k, v in extra.items()},
    )


def through_gate(handler):
    """Bot handlers run behind the member check, as in production (which
    also records each member's Telegram name)."""
    owner = getattr(handler, "__self__", None)
    if isinstance(owner, PellBot) and handler.__name__ != "start":
        return owner.authorized(handler)
    return handler


def run(handler, data, user_id=OWNER):
    replies = []
    message = SimpleNamespace(
        reply_text=AsyncMock(side_effect=lambda text, reply_markup=None: replies.append((text, reply_markup)))
    )
    query = SimpleNamespace(data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock())
    update = update_for(user_id)
    update.callback_query = query
    asyncio.run(through_gate(handler)(update, SimpleNamespace()))
    return query, replies


def command(handler, user_id=OWNER, args=None, bot=None):
    chat = SimpleNamespace(reply_text=AsyncMock())
    update = update_for(user_id)
    update.message = chat
    context = SimpleNamespace(args=args or [], bot=bot or SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(through_gate(handler)(update, context))
    if not chat.reply_text.call_args:
        return None, None
    return chat.reply_text.call_args.args[0], chat.reply_text.call_args.kwargs.get("reply_markup")


def buttons(markup):
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def edited(query):
    return query.edit_message_text.call_args.args[0]


# --- the hidden-line flow -------------------------------------------------


def test_board_hides_every_line(pell):
    text, markup = command(pell.bait)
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
    command(pell.bait)
    query, _ = run(pell.show, "show:1")
    text = edited(query)
    markup = query.edit_message_text.call_args.kwargs["reply_markup"]
    assert "Florida Panthers @ Philadelphia Flyers: Panthers -120 / Flyers +100" in text
    assert text.count("🙈 line hidden") == 2
    assert buttons(markup)[:2] == [("Panthers -120", "pick:a:-120:1"), ("Flyers +100", "pick:h:100:1")]
    assert ("👀 Reveal all", "show:*") in buttons(markup)
    assert pell.store.revealed_ids(OWNER) == {"1"}


def test_reveal_all(pell):
    command(pell.bait)
    query, _ = run(pell.show, "show:*")
    assert "🙈" not in edited(query)
    assert pell.store.revealed_ids(OWNER) == {"1", "2", "3"}


def test_pick_logs_price_on_button_and_redraws(pell):
    command(pell.bait)
    run(pell.show, "show:2")
    pell.feed.games[1] = Game("2", "Utah Mammoth", "Colorado Avalanche", NOW + timedelta(hours=9), 125, -145)
    pell._fetched_at = 0
    query, replies = run(pell.pick, "pick:a:133:2")
    pick = pell.store.picks_for(OWNER, ["2"])["2"]
    assert (pick["team"], pick["price"], pick["book_price"]) == ("Utah Mammoth", 133, 125)
    assert pick["revealed_at"] is not None
    assert "🎣 Mammoth +133" in edited(query)
    markup = query.edit_message_text.call_args.kwargs["reply_markup"]
    assert all(not data.endswith(":2") for _, data in buttons(markup))
    confirmation, undo = replies[0]
    assert "Bait logged: Mammoth ML +133 @ Bovada" in confirmation
    assert "moved to +125" in confirmation
    assert buttons(undo) == [("↩️ Undo & re-pick", f"undo:{pick['id']}")]


def test_second_pick_on_same_game_is_refused(pell):
    command(pell.bait)
    run(pell.show, "show:1")
    run(pell.pick, "pick:a:-120:1")
    query, replies = run(pell.pick, "pick:h:100:1")
    assert replies == []
    assert query.answer.call_args.kwargs.get("show_alert") is True
    assert pell.store.picks_for(OWNER, ["1"])["1"]["side"] == "a"


def test_undo_then_repick(pell):
    command(pell.bait)
    run(pell.show, "show:1")
    run(pell.pick, "pick:a:-120:1")
    pick_id = pell.store.picks_for(OWNER, ["1"])["1"]["id"]
    query, _ = run(pell.undo, f"undo:{pick_id}")
    assert pell.store.picks_for(OWNER, ["1"]) == {}
    assert edited(query).startswith("↩️ Removed Panthers -120")
    markup = query.edit_message_text.call_args.kwargs["reply_markup"]
    assert buttons(markup) == [("Panthers -120", "repick:a:-120:1"), ("Flyers +100", "repick:h:100:1")]
    query, replies = run(pell.pick, "repick:h:100:1")
    assert replies == []
    assert "Bait logged: Flyers ML +100" in edited(query)
    assert pell.store.picks_for(OWNER, ["1"])["1"]["team"] == "Philadelphia Flyers"


def test_started_or_pulled_game_cannot_be_picked(pell):
    command(pell.bait)
    run(pell.show, "show:*")
    pell.feed.games = [g for g in pell.feed.games if g.id != "3"]
    pell._fetched_at = 0
    query, replies = run(pell.pick, "pick:a:110:3")
    assert replies == [] and pell.store.picks_for(OWNER, ["3"]) == {}
    assert "off the board" in edited(query)


# --- members ----------------------------------------------------------------


def test_stranger_is_turned_away(pell):
    text, _ = command(pell.start, STRANGER)
    assert "invite-only" in text
    called = []

    async def handler(update, context):
        called.append(True)

    query, _ = run(pell.authorized(handler), "show:1", STRANGER)
    assert called == []
    assert "invite-only" in query.answer.call_args.args[0]
    assert pell.store.member(STRANGER) is None


def test_invite_link_works_once(pell):
    text, _ = command(pell.invite)
    link = text.split("\n")[-1]
    assert link.startswith("https://t.me/puck_guesser_bot?start=")
    code = link.split("=", 1)[1]
    bot = SimpleNamespace(send_message=AsyncMock())
    text, _ = command(pell.start, SAM, args=[code], bot=bot)
    assert text.startswith("✅ Welcome to Pell, Sam!")
    bot.send_message.assert_awaited_once_with(OWNER, "✅ Sam joined Pell.")
    assert pell.store.member(SAM)["invited_by"] == OWNER
    text, _ = command(pell.start, STRANGER, args=[code])
    assert "already used or has expired" in text
    assert pell.store.member(STRANGER) is None


def test_invite_expires(pell):
    code = pell.store.create_invite(OWNER, NOW - timedelta(days=8))
    assert pell.store.redeem_invite(code, SAM, "Sam", None, NOW) is None


def test_owner_only_commands(pell):
    add_member(pell)
    called = []

    async def handler(update, context):
        called.append(update.effective_user.id)

    command(pell.authorized(handler, owner_only=True), SAM)
    command(pell.authorized(handler, owner_only=True), OWNER)
    assert called == [OWNER]


def test_members_and_remove(pell):
    add_member(pell)
    text, markup = command(pell.members)
    assert "Pell members (2)" in text and "• Sam · joined Dec 14 · 0 picks" in text
    assert buttons(markup) == [("🚫 Remove Sam", f"remove:{SAM}")]
    query, _ = run(pell.remove, f"remove:{SAM}")
    assert pell.store.member(SAM) is None
    assert "Pell members (1)" in edited(query)
    run(pell.remove, f"remove:{OWNER}")
    assert pell.store.member(OWNER) is not None


def test_each_member_has_own_reveals_picks_and_stats(pell):
    add_member(pell)
    command(pell.bait)
    run(pell.show, "show:1")
    run(pell.pick, "pick:a:-120:1")
    # Sam's board: still hidden for him, and the owner's pick only as a count.
    text, markup = command(pell.bait, SAM)
    assert text.count("🙈 line hidden") == 3
    assert "👥 1 pick" in text and "Panthers -120" not in text
    assert ("👀 Panthers @ Flyers", "show:1") in buttons(markup)
    # Revealing shows the line and who took what.
    query, _ = run(pell.show, "show:1", SAM)
    assert "Panthers -120 / Flyers +100 · 👥 Asce Panthers -120" in edited(query)
    _, replies = run(pell.pick, "pick:h:100:1", SAM)
    assert "👥 Also on this game: Asce Panthers -120" in replies[0][0]
    assert pell.store.picks_for(SAM, ["1"])["1"]["team"] == "Philadelphia Flyers"
    assert pell.store.picks_for(OWNER, ["1"])["1"]["team"] == "Florida Panthers"
    # Sam can't undo the owner's pick.
    owner_pick = pell.store.picks_for(OWNER, ["1"])["1"]["id"]
    run(pell.undo, f"undo:{owner_pick}", SAM)
    assert pell.store.picks_for(OWNER, ["1"]) != {}
    assert "Pending: 1 (Flyers +100)" in command(pell.stats, SAM)[0]
    assert "Pending: 1 (Panthers -120)" in command(pell.stats, OWNER)[0]


def test_everyone_picks_respects_hidden_lines(pell):
    add_member(pell)
    command(pell.bait, SAM)
    run(pell.show, "show:*", SAM)
    run(pell.pick, "pick:a:-120:1", SAM)
    run(pell.pick, "pick:a:110:3", SAM)
    run(pell.show, "show:1")
    text, _ = command(pell.everyone)
    assert "Sam: Panthers -120" in text
    assert "Blue Jackets @ Rangers\n   👥 1 pick · 👀 the line on /bait to see them" in text
    assert "+110" not in text
    text, _ = command(pell.everyone, SAM)
    assert "You: Panthers -120" in text and "You: Blue Jackets +110" in text


def test_grading(pell, monkeypatch):
    add_member(pell)
    command(pell.bait)
    run(pell.show, "show:*")
    run(pell.pick, "pick:a:-120:1")
    run(pell.pick, "pick:a:133:2")
    run(pell.show, "show:1", SAM)
    run(pell.pick, "pick:h:100:1", SAM)
    later = NOW + timedelta(hours=12)
    monkeypatch.setattr(bot_module, "utc_now", lambda: later)
    pell.espn = FakeEspn(
        [
            Result("Florida Panthers", "Philadelphia Flyers", 3, 2, "final"),
            Result("Utah Mammoth", "Colorado Avalanche", 1, 4, "final"),
        ]
    )
    assert asyncio.run(pell.grade()) == 3
    assert {str(day) for day in pell.espn.days} == {"2026-12-14"}
    stats = format_stats(pell.store.all_picks(OWNER), EASTERN)
    assert "• All: 1-1, -0.17u" in stats
    assert "• Small favorite (-101 to -150): 1-0, +0.83u" in stats
    assert "• Small dog (+100 to +150): 0-1, -1.00u" in stats
    assert "• Road team: 1-1" in stats
    assert "• All: 0-1, -1.00u" in format_stats(pell.store.all_picks(SAM), EASTERN)


def test_single_user_database_migrates_to_owner(tmp_path):
    path = tmp_path / "pell.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE reveals (event_id TEXT PRIMARY KEY, revealed_at TEXT NOT NULL,
            away_ml INTEGER, home_ml INTEGER);
        CREATE TABLE picks (id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
            side TEXT NOT NULL, team TEXT NOT NULL, price INTEGER NOT NULL, book_price INTEGER,
            picked_at TEXT NOT NULL, revealed_at TEXT, away TEXT NOT NULL, home TEXT NOT NULL,
            start TEXT NOT NULL, result TEXT, away_score INTEGER, home_score INTEGER, graded_at TEXT);
        INSERT INTO reveals VALUES ('1', '2026-12-14T17:00:00Z', -120, 100);
        INSERT INTO picks (event_id, side, team, price, picked_at, away, home, start)
            VALUES ('1', 'a', 'Florida Panthers', -120, '2026-12-14T17:01:00Z',
                    'Florida Panthers', 'Philadelphia Flyers', '2026-12-15T00:00:00Z');
        """
    )
    db.commit()
    db.close()
    store = Store(path)
    store.initialize(OWNER, NOW)
    store.initialize(OWNER, NOW)
    assert store.revealed_ids(OWNER) == {"1"}
    assert store.all_picks(OWNER)[0]["team"] == "Florida Panthers"
    assert store.member(OWNER) is not None


def test_profit():
    assert profit(-120, True) == pytest.approx(0.8333, abs=1e-3)
    assert profit(150, True) == 1.5
    assert profit(-300, False) == -1.0


# --- 🆕 alerts --------------------------------------------------------------


class FakeTelegram:
    def __init__(self, refuse=()):
        self.sent = []
        self.refuse = set(refuse)

    async def send_message(self, chat_id, text, reply_markup=None):
        from telegram.error import Forbidden

        if chat_id in self.refuse:
            raise Forbidden("blocked")
        self.sent.append((chat_id, text, reply_markup))
        return SimpleNamespace(message_id=100 + len(self.sent))


def at(monkeypatch, moment):
    monkeypatch.setattr(bot_module, "utc_now", lambda: moment)


# 17:00 UTC is 9 AM Pacific and noon Eastern: everyone is awake.
NEW_GAME = Game("4", "Seattle Kraken", "Nashville Predators", NOW + timedelta(hours=10), 140, -165)


def seeded(pell, monkeypatch):
    add_member(pell)
    telegram = FakeTelegram()
    at(monkeypatch, NOW)
    assert asyncio.run(pell.alerts(telegram)) == 0  # first run: seed only
    return telegram


def test_first_run_only_seeds(pell, monkeypatch):
    telegram = seeded(pell, monkeypatch)
    at(monkeypatch, NOW + timedelta(hours=2))
    assert asyncio.run(pell.alerts(telegram)) == 0
    assert telegram.sent == []


def test_new_game_is_batched_then_sent_hidden_to_every_member(pell, monkeypatch):
    telegram = seeded(pell, monkeypatch)
    pell.feed.games.append(NEW_GAME)
    at(monkeypatch, NOW + timedelta(minutes=5))
    assert asyncio.run(pell.alerts(telegram)) == 0  # batch still open
    at(monkeypatch, NOW + timedelta(minutes=20))
    assert asyncio.run(pell.alerts(telegram)) == 2
    assert {chat for chat, _, _ in telegram.sent} == {OWNER, SAM}
    _, text, markup = telegram.sent[0]
    assert text.startswith("🆕 New NHL bait to consider (1 game).")
    assert "Seattle Kraken @ Nashville Predators: 🙈 line hidden" in text
    assert "+140" not in text and "Panthers" not in text
    assert buttons(markup) == [("👀 Kraken @ Predators", "ashow:4")]
    # Each game is announced once.
    at(monkeypatch, NOW + timedelta(minutes=40))
    assert asyncio.run(pell.alerts(telegram)) == 0


def test_batch_closes_an_hour_after_its_first_game(pell, monkeypatch):
    telegram = seeded(pell, monkeypatch)
    pell.feed.games.append(NEW_GAME)
    for minutes in (5, 15, 25, 35, 45, 55):
        pell.feed.games.append(
            Game(f"n{minutes}", "Boston Bruins", f"Team {minutes}", NOW + timedelta(hours=10), 100, -120)
        )
        at(monkeypatch, NOW + timedelta(minutes=minutes))
        assert asyncio.run(pell.alerts(telegram)) == 0
    at(monkeypatch, NOW + timedelta(minutes=65))
    assert asyncio.run(pell.alerts(telegram)) == 2
    assert "(7 games)" in telegram.sent[0][1]


def test_reveal_and_pick_from_an_alert(pell, monkeypatch):
    telegram = seeded(pell, monkeypatch)
    pell.feed.games.append(NEW_GAME)
    at(monkeypatch, NOW + timedelta(minutes=5))
    asyncio.run(pell.alerts(telegram))
    at(monkeypatch, NOW + timedelta(minutes=20))
    asyncio.run(pell.alerts(telegram))
    message_id = next(i for i, (chat, _, _) in enumerate(telegram.sent, 101) if chat == OWNER)

    def tap(data):
        replies = []
        query = SimpleNamespace(
            data=data,
            message=SimpleNamespace(
                message_id=message_id,
                reply_text=AsyncMock(side_effect=lambda text, reply_markup=None: replies.append(text)),
            ),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = update_for(OWNER)
        update.callback_query = query
        asyncio.run(pell.authorized(pell.show if "show" in data else pell.pick)(update, SimpleNamespace()))
        return query, replies

    query, _ = tap("ashow:4")
    text = edited(query)
    assert text.startswith("🆕") and "Kraken +140 / Predators -165" in text
    assert "Panthers" not in text  # only the alert's games, not the whole board
    assert buttons(query.edit_message_text.call_args.kwargs["reply_markup"]) == [
        ("Kraken +140", "apick:a:140:4"),
        ("Predators -165", "apick:h:-165:4"),
    ]
    query, replies = tap("apick:a:140:4")
    assert "🎣 Kraken +140" in edited(query) and edited(query).startswith("🆕")
    assert "Bait logged: Kraken ML +140" in replies[0]
    assert pell.store.picks_for(OWNER, ["4"])["4"]["price"] == 140


def test_quiet_hours_pacific_for_owner_eastern_for_others(pell, monkeypatch):
    telegram = seeded(pell, monkeypatch)
    pell.feed.games.append(Game("5", "Dallas Stars", "Vegas Golden Knights", NOW + timedelta(days=1, hours=6), 105, -125))
    # 07:00 UTC Dec 15 = 11 PM Pacific (owner quiet), 2 AM Eastern (Sam quiet).
    night = datetime(2026, 12, 15, 7, 0, tzinfo=UTC)
    at(monkeypatch, night)
    asyncio.run(pell.alerts(telegram))
    at(monkeypatch, night + timedelta(minutes=20))
    assert asyncio.run(pell.alerts(telegram)) == 0
    # 14:00 UTC = 9 AM Eastern (Sam awake), 6 AM Pacific (owner still quiet).
    at(monkeypatch, datetime(2026, 12, 15, 14, 0, tzinfo=UTC))
    assert asyncio.run(pell.alerts(telegram)) == 1
    assert telegram.sent[-1][0] == SAM
    # 17:00 UTC = 9 AM Pacific: the owner gets it now.
    at(monkeypatch, datetime(2026, 12, 15, 17, 0, tzinfo=UTC))
    assert asyncio.run(pell.alerts(telegram)) == 1
    assert telegram.sent[-1][0] == OWNER


def test_alert_skips_revealed_and_blocked(pell, monkeypatch):
    telegram = seeded(pell, monkeypatch)
    telegram.refuse = {SAM}
    pell.feed.games.append(NEW_GAME)
    at(monkeypatch, NOW + timedelta(minutes=5))
    asyncio.run(pell.alerts(telegram))
    pell.store.reveal(OWNER, NEW_GAME, NOW + timedelta(minutes=6))
    at(monkeypatch, NOW + timedelta(minutes=20))
    assert asyncio.run(pell.alerts(telegram)) == 0
    # Sam blocked the bot: recorded, never retried.
    assert pell.store.alert_candidates(SAM) == []

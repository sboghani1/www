import asyncio
import gzip
import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from telegram.ext import CallbackQueryHandler, CommandHandler

from live_bet import watch
from live_bet.bot import allowed, configured_app
from live_bet.card import png, prompt
from live_bet.espn import break_window, final_score, half, stamp
from live_bet.markets import archive_rows, archived, bovada, manual
from live_bet.store import Board, Store

HERE = Path(__file__).parent
NOW = datetime(2026, 1, 1, 19, 4, 10, tzinfo=UTC)


def load(file):
    return json.loads(file.read_text())


@pytest.fixture
def sample():
    s = load(HERE / "fixtures/synthetic-summary.json")
    d = load(HERE / "fixtures/synthetic-quotes.json")
    h = half(s, "nba", d["event"])
    return s, d, h, manual(d, s, h, NOW)


@pytest.mark.parametrize("sport,event,score,stat", [
    ("nba", "401910149", (49, 51), ("Made threes", 5, 10)),
    ("nfl", "401873133", (7, 14), ("Drive yards", 110, 185)),
])
def test_real_halves_and_future_blindness(sport, event, score, stat):
    s = load(HERE.parent / "examples" / f"{sport}-{event}.json")
    original = half(s, sport, event)
    assert original.scores == score and stat in original.stats
    c = s["header"]["competitions"][0]
    c["competitors"][0]["score"] = "999"
    c["competitors"][0]["linescores"][2] = {"displayValue": "888"}
    s["boxscore"] = s["article"] = s["pickcenter"] = "future spoiler"
    if sport == "nba":
        s["plays"].append({"period": {"number": 3}, "scoringPlay": True, "scoreValue": 3, "team": {"id": "17"}})
    else:
        s["drives"]["previous"][-1]["yards"] = 9999
    assert half(s, sport, event) == original
    image = png(original)
    assert Image.open(BytesIO(image)).width == 800
    caption, buttons = prompt(Board(1, original, None), "replay")
    assert "no verified" in caption and not buttons and "999" not in caption


@pytest.mark.parametrize("away,home,highlight", [(7, 5, "left"), (3, 5, "right"), (5, 5, None)])
def test_stats_highlight_only_the_larger_value(sample, away, home, highlight):
    h = replace(sample[2], stats=(("Made threes", away, home),))
    with Image.open(BytesIO(png(h))) as image:
        for side, box in (("left", (0, 0, image.width // 2, image.height)),
                          ("right", (image.width // 2, 0, image.width, image.height))):
            colors = image.crop(box).getcolors(image.width * image.height)
            has_green = any(g > r + 30 and g > b + 15 for _, (r, g, b) in colors)
            assert has_green == (side == highlight)


def test_manual_requires_identity_evidence_and_break(sample):
    s, data, h, _ = sample
    for update in ({"event": "2"}, {"away_home": ["HST", "TRV"]}, {"evidence": " "},
                   {"captured_at": "2026-01-01T18:59:59Z"}, {"captured_at": "2026-01-01T19:15:00Z"},
                   {"captured_at": "2026-01-01T19:04:00"}):
        with pytest.raises(ValueError):
            manual(data | update, s, h, NOW + timedelta(hours=5))
    for changes in ({"status": "suspended"}, {"include_ot": "yes"},
                    {"outcomes": {"home": {"line": 2, "price": -110}}}):
        with pytest.raises(ValueError):
            manual(data | {"markets": [data["markets"][0] | changes]}, s, h, NOW)
    with pytest.raises(ValueError, match="Q3"):
        manual(data, s | {"plays": s["plays"][:1]}, h, NOW)


def test_grades_all_quoted_sides_with_ot_and_pushes(sample):
    s, _, _, cap = sample
    final = final_score(s)
    assert [q.grade(final)[0] for q in cap.choices] == [
        "Push", "Push", "Win", "Loss", "Loss", "Win", "Push", "Push",
    ]
    assert cap.choices[-1].grade(final)[1] == (53, 59)
    assert replace(cap.choices[-1], include_ot=False).grade(final) == ("Win", (43, 51))


def test_frozen_board_idempotency_expiry_and_restart(sample, tmp_path):
    s, _, h, cap = sample
    path = tmp_path / "practice.db"
    st = Store(path)
    card = st.save(h, cap, live=True)
    t = NOW.timestamp()
    st.issue(1, card, "live", t)
    assert st.available(1, "replay", t) == []
    with pytest.raises(ValueError, match="Open the card"):
        st.pick(2, card, "live", 0, t)
    with pytest.raises(ValueError, match="expired"):
        st.pick(1, card, "live", 0, t+121)
    assert "waiting for final" in st.pick(1, card, "live", 0, t)
    with pytest.raises(ValueError, match="already locked"):
        st.pick(1, card, "live", 1, t)
    updated = replace(cap, at=NOW.isoformat(), choices=tuple(replace(q, price=-130) for q in cap.choices))
    newer = st.save(h, updated, live=True)
    st.issue(2, newer, "live", t)
    assert "Pass (ungraded)" in st.pick(2, newer, "live", -1, t)
    with pytest.raises(ValueError, match="conflicting"):
        st.save(h, replace(updated, at=cap.at))
    # A lagging live status could have allowed this; never offer it on replay.
    st.save(h, replace(updated, at="2026-01-01T19:16:00+00:00"), live=True)
    st.db.close()
    st = Store(path)
    st.save(h, final=final_score(s), window=break_window(s, h.sport))
    assert "Push" in st.recent(1)[0] and "(-105)" in st.recent(1)[0]
    assert st.available(1, "replay", t) == [] and st.available(3, "replay", t) == [newer]
    assert not st.available(3, "live", t)


def raw_event(h, cap):
    groups = []
    for i in range(0, len(cap.choices), 2):
        choices = cap.choices[i:i+2]
        groups.append({
            "description": "Point Spread" if choices[0].market == "spread" else "Total",
            "period": {"abbreviation": "G" if choices[0].period == "game" else "2H"},
            "status": "O", "outcomes": [{
                "status": "O", "type": {"away": "A", "home": "H", "over": "O", "under": "U"}[q.side],
                "price": {"handicap": str(q.line), "american": str(q.price)}} for q in choices]})
    return {"id": "fixture-book-id", "type": "GAMEEVENT", "live": True, "status": "U",
            "startTime": int(stamp(h.start).timestamp()*1000),
            "lastModified": int(stamp(cap.at).timestamp()*1000),
            "competitors": [{"home": bool(i), "name": n} for i, n in enumerate(h.names)],
            "displayGroups": [{"markets": groups}]}


def test_nba_collector_archive_reads_raw_and_rejects_late_closed_stale(sample, tmp_path):
    s, _, h, cap = sample
    raw = raw_event(h, cap)
    raw["displayGroups"][0]["markets"][0]["outcomes"][1]["status"] = "S"
    clock = "20260101T190400Z"
    path = tmp_path / "captures.jsonl"
    row = {"espn": {"espn_id": h.event, "period": 2, "state": "in", "status_name": "STATUS_HALFTIME",
                    "away": {"score": 48}, "home": {"score": 40}},
           "captured_utc": clock, "checkpoint": "half", "late": False, "bovada_live": True,
           "bovada_event_id": raw["id"], "same_line_as_previous_checkpoint": False}
    path.write_text("\n".join(json.dumps(r) for r in [row, row | {"late": True},
                                                       row | {"checkpoint": "q1"}])+"\n")
    (tmp_path / "raw").mkdir()
    file = tmp_path / "raw" / f"bovada_{clock}.json.gz"
    def write():
        file.write_bytes(gzip.compress(("[]\n" + json.dumps([{
            "path": [{"link": "/basketball/nba"}], "events": [raw]}])).encode()))
    write()
    r, = archive_rows(path)[h.event]
    obs = archived(path, r, s, h, NOW)
    assert obs.book == "Bovada" and obs.choices == cap.choices[2:]
    with pytest.raises(ValueError, match="trustworthy"):
        archived(path, r | {"same_line_as_previous_checkpoint": True}, s, h, NOW)
    raw["lastModified"] -= 150000
    write()
    with pytest.raises(ValueError, match="old"):
        archived(path, r, s, h, NOW)
    raw["live"] = False
    with pytest.raises(ValueError, match="matching live"):
        bovada(raw, h, NOW)


def test_nfl_watch_captures_during_break_then_settles(sample, tmp_path, monkeypatch):
    _, _, _, cap = sample
    s = load(HERE.parent / "examples/nfl-401873133.json")
    h = half(s, "nfl", "401873133")
    cap = replace(cap, at="2026-12-20T19:27:00+00:00")
    clock = stamp(cap.at)
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return clock
    monkeypatch.setattr(watch, "datetime", Clock)
    live = deepcopy(s)
    c = live["header"]["competitions"][0]
    c["status"] = {"period": 2, "type": {"state": "in", "name": "STATUS_HALFTIME"}}
    live["drives"]["previous"].pop()
    status = c["status"]
    monkeypatch.setattr(watch, "espn", lambda *a, **k: {"events": [{"id": h.event, "status": status}]})
    monkeypatch.setattr(watch, "load_summary", lambda *a: live if status["type"]["state"] == "in" else s)
    event = raw_event(h, cap)
    monkeypatch.setattr(watch, "nfl_events", lambda: [event])
    st = Store(tmp_path / "watch.db")
    cards, done = watch.tick(st, "nfl", "20261220", None)
    assert not done and cards == st.available(7, "live", clock.timestamp()) and len(cards) == 1
    st.issue(7, cards[0], "live", clock.timestamp())
    assert "waiting for final" in st.pick(7, cards[0], "live", 2, clock.timestamp())
    status = s["header"]["competitions"][0]["status"]
    assert watch.tick(st, "nfl", "20261220", None) == ([], True)
    assert "Loss" in st.recent(7)[0]


def test_private_replay_telegram_flow_without_network(sample, tmp_path, monkeypatch):
    s, _, h, cap = sample
    st = Store(tmp_path / "bot.db")
    st.save(h, cap, final=final_score(s), window=break_window(s, h.sport))
    for key, value in {"LIVE_BET_USER_ID": "7", "LIVE_BET_BOT_TOKEN": "123:unused",
                       "LIVE_BET_BOT_USERNAME": "unused_test_bot"}.items():
        monkeypatch.setenv(key, value)
    app = configured_app(st)  # never initialize or poll Telegram
    commands = next(x.callback for x in app.handlers[0] if isinstance(x, CommandHandler))
    callback = next(x.callback for x in app.handlers[0] if isinstance(x, CallbackQueryHandler))
    msg = SimpleNamespace(text="/replay", reply_text=AsyncMock(), reply_photo=AsyncMock())
    update = SimpleNamespace(effective_chat=SimpleNamespace(type="group", id=7),
                             effective_user=SimpleNamespace(id=7), effective_message=msg)
    ctx = SimpleNamespace(args=[])
    asyncio.run(commands(update, ctx))
    msg.reply_text.assert_not_called()
    update.effective_chat.type = "private"
    assert not allowed(update, 8)
    asyncio.run(commands(update, ctx))
    menu = msg.reply_text.call_args.kwargs["reply_markup"]
    q = SimpleNamespace(data=menu.inline_keyboard[0][0].callback_data, answer=AsyncMock(), message=msg,
                        edit_message_reply_markup=AsyncMock())
    update.callback_query = q
    asyncio.run(callback(update, ctx))
    photo = msg.reply_photo.call_args
    assert photo.args[0][:8] == b"\x89PNG\r\n\x1a\n"
    keys = photo.kwargs["reply_markup"].inline_keyboard
    assert len(keys) == 5 and keys[2][1].text == "2H · HST -5.5 (-125)"
    assert "Full game" in photo.kwargs["caption"] and "2nd half only" in photo.kwargs["caption"]
    assert "101" not in photo.kwargs["caption"]
    q.data = keys[2][1].callback_data
    asyncio.run(callback(update, ctx))
    assert "Win · period score TRV 53, HST 59" in msg.reply_text.call_args.args[0]
    q.data = keys[-1][0].callback_data
    asyncio.run(callback(update, ctx))
    assert q.answer.call_args.kwargs["show_alert"] and "locked" in q.answer.call_args.args[0]

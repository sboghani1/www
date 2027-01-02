import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from telegram.ext import CallbackQueryHandler, CommandHandler

from live_bet import bot as bot_module
from live_bet import game_picker, season
from live_bet.first_half import PLAYER_KEYS, NotPlaying, cached_market_stamp, eastern_stamp, project
from live_bet.store import Store
from live_bet.wide_card import wide_png

NOW = datetime(2026, 12, 23, 23, 15, tzinfo=UTC)


def status(p, name="STATUS_IN_PROGRESS", state="in"):
    return {
        "period": p,
        "displayClock": "4:00",
        "type": {"name": name, "state": state, "completed": state == "post"},
    }


def play(i, p, kind, tid=None, aids=(), points=0, clock="0.0"):
    return {
        "sequenceNumber": str(i),
        "period": {"number": p},
        "clock": {"displayValue": clock},
        "type": {"text": kind},
        "team": {"id": tid},
        "text": kind,
        "shortDescription": kind,
        "participants": [{"athlete": {"id": a}} for a in aids],
        "shootingPlay": bool(points),
        "scoringPlay": bool(points),
        "pointsAttempted": points,
        "scoreValue": points,
    }


def snapshot():
    teams, players, boxes = [], [], []
    for i, (tid, score) in enumerate((("1", 2), ("2", 3))):
        t = {"id": tid, "abbreviation": f"T{tid}", "displayName": f"Team {tid}"}
        teams.append(
            {
                "team": t,
                "score": str(score),
                "homeAway": ("away", "home")[i],
                "linescores": [{"displayValue": str(n)} for n in ((2, 0), (0, 3))[i]],
            }
        )
        athletes = []
        for j in range(6):
            pts = score if j == (0, 5)[i] else 0
            line = [
                "12",
                str(pts),
                "0",
                "0",
                "1-1" if pts else "0-0",
                "1-1" if pts == 3 else "0-0",
                "0-0",
                "0",
            ]
            athletes.append(
                {
                    "athlete": {"id": tid + str(j), "displayName": f"Player {tid}{j}"},
                    "stats": line,
                    "starter": j < 5,
                    "didNotPlay": False,
                }
            )
        players.append({"team": t, "statistics": [{"keys": list(PLAYER_KEYS), "athletes": athletes}]})
        boxes.append(
            {
                "team": t,
                "statistics": [
                    {"name": k, "displayValue": v}
                    for k, v in [
                        ("totalRebounds", "8"),
                        ("offensiveRebounds", "2"),
                        ("assists", "3"),
                        ("totalTurnovers", "0"),
                        ("fieldGoalsMade-fieldGoalsAttempted", "1-1"),
                        ("threePointFieldGoalsMade-threePointFieldGoalsAttempted", ("0-0", "1-1")[i]),
                        ("freeThrowsMade-freeThrowsAttempted", "0-0"),
                    ]
                ],
            }
        )
    return {
        "header": {
            "id": "123",
            "league": {"slug": "nba"},
            "season": {"year": 2027, "type": 2},
            "competitions": [
                {
                    "date": "2026-12-23T21:00Z",
                    "competitors": teams,
                    "status": status(2, "STATUS_HALFTIME"),
                }
            ],
        },
        "boxscore": {"players": players, "teams": boxes},
        "plays": [
            play(1, 1, "Shot", "1", ["10"], 2, "10:01"),
            play(2, 1, "End Period"),
            play(3, 2, "Substitution", "2", ["25", "24"], clock="12:00"),
            play(4, 2, "Shot", "2", ["25"], 3, "5:05"),
            play(5, 2, "End Period"),
        ],
        "pickcenter": [
            {
                "provider": {"name": "DraftKings"},
                "pointSpread": {
                    "away": {"live": {"line": "+2.5", "odds": "-110"}},
                    "home": {"live": {"line": "-2.5", "odds": "-110"}},
                },
            }
        ],
    }


def test_q1_partial_q2_late_and_final_are_distinct():
    s = snapshot()
    c = s["header"]["competitions"][0]
    late = deepcopy(s)
    lc = late["header"]["competitions"][0]
    lc["status"] = status(4)
    for t in lc["competitors"]:
        t["score"] = "93"
        t["linescores"].extend([{"displayValue": "47"}, {"displayValue": "43"}])
    for b in late["boxscore"]["players"]:
        for a in b["statistics"][0]["athletes"]:
            a["stats"] = ["999"] * len(PLAYER_KEYS)
    late["boxscore"]["teams"][0]["statistics"][0]["displayValue"] = "999"
    late["plays"].append(play(99, 3, "Shot", "2", ["25"], 3))
    late["pickcenter"][0]["pointSpread"]["away"]["live"]["line"] = "+99"
    r = project(late, "nba", "123", NOW)
    assert [t.points for t in r.teams] == [2, 3]
    assert not r.market_stamp and all(t.spread == "—" for t in r.teams)
    assert r.teams[1].bench == [("Player 25", ["12:00", 3, 0, 0, "1/1", "1/1", "0/0", 0])]
    assert dict((k, (a, b)) for k, a, b in r.stats)["Rebounds"] == (0, 0)
    # No third/fourth-period input may change a reconstruction.
    late["plays"][-1] = play(100, 4, "Shot", "1", ["10"], 2)
    assert project(late, "nba", "123", NOW) == r
    for phase in (status(0, "STATUS_SCHEDULED", "pre"), status(4, "STATUS_FINAL", "post")):
        lc["status"] = phase
        with pytest.raises(NotPlaying):
            project(late, "nba", "123", NOW)
    c["status"] = status(1)
    s["plays"] = s["plays"][:1]
    for t in c["competitors"]:
        t["score"] = t["linescores"][0]["displayValue"]
        t["linescores"] = t["linescores"][:1]
    partial = project(s, "nba", "123", NOW)
    assert partial.phase.startswith("First half so far · Q1")
    assert [t.q2 for t in partial.teams] == [None, None] and not partial.market_stamp


def test_halftime_capture_survives_late_request_and_rejects_final(tmp_path, monkeypatch):
    s = snapshot()
    monkeypatch.setattr(game_picker, "espn", lambda *a, **kw: s)
    monkeypatch.setattr(game_picker, "season_rows", lambda *a: [])
    photo, caption, poll = game_picker.first_half_card("nba", "123", tmp_path)
    assert "Halftime" in caption and Image.open(BytesIO(photo)).format == "PNG"
    assert poll.options == ("Team 1 +2.5 (-110)", "Team 2 -2.5 (-110)")
    path = tmp_path / "nba-123-half.json"
    saved = json.loads(path.read_text())
    assert poll.description == (
        f"Halftime: T1 2, T2 3. DraftKings via ESPN · {saved['market_stamp']}."
    )
    s["header"]["competitions"][0]["status"] = status(5)
    s["boxscore"] = {}
    s["pickcenter"] = []
    s["plays"].append(play(6, 3, "Shot", "1", ["10"], 2))
    assert game_picker.first_half_card("nba", "123", tmp_path) == (photo, caption, poll)
    s["header"]["competitions"][0]["status"] = status(5, "STATUS_FINAL", "post")
    with pytest.raises(NotPlaying):
        game_picker.first_half_card("nba", "123", tmp_path)


@pytest.mark.parametrize("label", ["04:44:40 UTC", "Dec 23, 04:44:40 UTC"])
def test_legacy_market_time_matches_new_poll_when_eastern_day_differs(label):
    tip = datetime(2026, 12, 23, 3, 30, tzinfo=UTC)
    capture = datetime(2026, 12, 23, 4, 44, 40, tzinfo=UTC)
    assert cached_market_stamp(label, tip) == eastern_stamp(capture) == "Dec 22, 11:44:40 PM EST"
    assert (
        cached_market_stamp("00:05:00 UTC", datetime(2026, 7, 3, 23, tzinfo=UTC))
        == "Jul 3, 8:05:00 PM EDT"
    )


def test_nfl_first_half_drives_exclude_second_half_and_handle_downs():
    s = snapshot()
    s["header"]["league"]["slug"] = "nfl"
    s["header"]["competitions"][0]["status"] = status(4)

    def drive(n, p, tid, yards, result):
        return dict(
            id=str(n),
            team={"id": tid},
            start={"period": {"number": p}},
            end={"period": {"number": p}},
            timeElapsed={"displayValue": "2:30"},
            yards=yards,
            offensivePlays=3,
            result=result,
            plays=[play(n, p, "Rush", tid)],
        )

    s["drives"] = {
        "previous": [
            drive(1, 1, "1", 18, "DOWNS"),
            drive(2, 2, "2", 14, "FG"),
            drive(3, 3, "1", 99, "TD"),
        ]
    }
    r = project(s, "nfl", "123", NOW)
    assert r.teams[0].possessions == [[1, "2:30", 3, 18, "Turnover on downs"]]
    assert r.teams[1].possessions[0][-1] == "Made FG"
    assert ("Drive yards", 18, 14) in r.stats and not r.market_stamp


def test_menu_spans_midnight_deduplicates_and_ignores_inactive(monkeypatch):
    calls = []

    def fake(sport, endpoint, dates):
        calls.append((sport, dates))
        if sport == "nfl":
            raise TimeoutError("unavailable")
        c = snapshot()["header"]["competitions"][0]
        return {
            "events": [
                {"id": str(i), "status": st, "competitions": [c], "date": c["date"]}
                for i, st in enumerate((status(0, state="pre"), status(4), status(4, state="post")))
            ]
        }

    monkeypatch.setattr(game_picker, "espn", fake)
    games, warnings = game_picker.live_games(datetime(2026, 12, 24, 6, tzinfo=UTC))
    assert set(calls) == {(s, d) for s in ("nba", "nfl") for d in ("20261223", "20261224")}
    assert [g.event for g in games] == ["1"] and len(warnings) == 2


def test_season_reference_excludes_selected_game_and_reuses_completed_games(tmp_path, monkeypatch):
    s = snapshot()
    old = deepcopy(s)
    c = old["header"]["competitions"][0]
    c["date"] = "2026-12-21T00:00Z"
    old["header"]["id"] = "91"
    c["status"] = status(4, "STATUS_FINAL", "post")
    hits = []

    def fake(sport, endpoint, **kw):
        if endpoint == "summary":
            hits.append(kw["event"])
            assert kw["event"] == "91"
            return old
        return {
            "season": {"year": 2027, "type": 2},
            "events": [
                {"id": eid, "date": dt, "competitions": [{"status": c["status"]}]}
                for eid, dt in [
                    ("91", c["date"]),
                    ("123", s["header"]["competitions"][0]["date"]),
                    ("99", "2027-01-01T00:00Z"),
                ]
            ],
        }

    monkeypatch.setattr(season, "espn", fake)
    monkeypatch.setattr(season, "league_table", lambda *a: {"1": {"2PT": ["1.0/1.0", 4]}})
    ref = season.season_rows(s, tmp_path)
    assert ref[0][0] == ref[1][0] == 1
    assert ref[0][1]["2PT", 0] == "1.0/1.0" and ref[1][1]["3PT", 1] == "1.0/1.0"
    assert ref[0][1]["2PT", 2] == "#4" and ref[1][1]["3PT", 2] == "—"
    assert season.season_rows(s, tmp_path) == ref and hits == ["91"]


def test_prior_day_league_ranks_are_full_game_rates_not_volumes(tmp_path, monkeypatch):
    ids = [str(i) for i in range(1, 31)]
    cutoff = datetime(2026, 12, 23, 5, tzinfo=UTC)

    def fetch(sport, endpoint, **kw):
        if endpoint == "teams":
            return {"sports": [{"leagues": [{"teams": [{"team": {"id": tid}} for tid in ids]}]}]}

        # All teams have one counted prior game; team 1 has one more counted final on the card date.
        def game(eid, date, kind="standard"):
            return {
                "id": eid,
                "date": date,
                "competitions": [{"type": {"slug": kind}, "status": {"type": {"completed": True}}}],
            }

        events = [
            game("101", "2026-12-21T00:00Z"),
            game("102", "2026-12-20T00:00Z", "commissioners-cup"),
        ]
        if endpoint == "teams/1/schedule":
            events.append(game("103", "2026-12-23T16:00Z"))
        return {"season": {"year": 2027, "type": 2}, "events": events}

    def totals(tid, year):
        full = {k: [8, 20] for k in season.METRICS if k != "TO"}
        full["TO"] = [12]
        if tid == "1":
            return 2, {k: ([10, 16] if k != "TO" else [8]) for k in full}
        if tid == "2":
            return 1, {k: ([7, 10] if k != "TO" else [4]) for k in full}
        return 1, full

    def later(directory, year, eid):
        assert eid == "103"
        return {"teams": {"1": [{}, {k: ([3, 6] if k != "TO" else [3]) for k in season.METRICS}]}}

    monkeypatch.setattr(season, "espn", fetch)
    monkeypatch.setattr(season, "season_totals", totals)
    monkeypatch.setattr(season, "cached_game", later)
    result = season.league_table(2027, cutoff, tmp_path)
    assert result["1"]["FG"] == ["7.0/10.0", 1] == result["2"]["FG"]
    assert result["3"]["FG"][1] == 3
    assert result["1"]["TO"] == ["5.0", 2] and result["2"]["TO"] == ["4.0", 1]
    monkeypatch.setattr(season, "season_totals", lambda *a: pytest.fail("league cache not reused"))
    assert season.league_table(2027, cutoff, tmp_path) == result
    assert season.rank_totals({"1": totals("1", 2027)}) == {"1": {}}


def test_telegram_button_delivers_card_only_to_requesting_chat(tmp_path, monkeypatch):
    for k, v in {
        "LIVE_BET_USER_ID": "7",
        "LIVE_BET_BOT_USERNAME": "example_bot",
        "LIVE_BET_BOT_TOKEN": "123:test",
    }.items():
        monkeypatch.setenv(k, v)
    store = Store(tmp_path / "practice.db")
    app = bot_module.configured_app(store)
    by_command = {
        cmd: h.callback for h in app.handlers[0] if isinstance(h, CommandHandler) for cmd in h.commands
    }
    handler = next(
        h.callback
        for h in app.handlers[0]
        if isinstance(h, CallbackQueryHandler) and h.pattern.match("games:list")
    )
    monkeypatch.setattr(
        bot_module,
        "live_games",
        lambda: ([game_picker.Game("nba", "123", "NBA · T1 @ T2 · Q3", "2026")], []),
    )

    def card(sport, event, cache):
        assert (sport, event) == ("nba", "123")
        return (
            b"image",
            "T1 at T2 · Halftime",
            game_picker.PollText("Question?", "Description.", ("A +2.5", "B -2.5")),
        )

    monkeypatch.setattr(bot_module, "first_half_card", card)
    tasks = []
    msg = NS(text="/start", reply_text=AsyncMock(), reply_photo=AsyncMock())
    actor = NS(id=7, is_bot=False)
    chat = NS(id=7, type="private")
    u = NS(
        effective_chat=chat,
        effective_user=actor,
        effective_message=msg,
        callback_query=NS(answer=AsyncMock()),
    )
    ctx = NS(
        args=[],
        application=NS(create_task=lambda coro, **kw: tasks.append(asyncio.create_task(coro))),
        bot=NS(id=3, get_chat=AsyncMock()),
    )
    store.authorize_linked_group(3, 7, -21, -98)
    store.configure_picker_target(3, 7, -21, "Example Group")
    msg.reply_photo.return_value = NS(message_id=42)
    asyncio.run(by_command["start"](u, ctx))
    button = msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    u.callback_query.data = button.callback_data
    asyncio.run(handler(u, ctx))
    rows = msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert rows[0][0].callback_data == "games:nba:123" and rows[-1][0].callback_data == "games:list"
    u.callback_query.data = rows[0][0].callback_data

    async def select():
        await handler(u, ctx)
        await asyncio.gather(*tasks)

    asyncio.run(select())
    assert msg.reply_photo.await_args.args == (b"image",)
    assert (
        msg.reply_photo.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text
        == "Send to Example Group"
    )
    assert store.picker_poll(3, 7, 42)["game"] == "nba:123"
    chat.type = "supergroup"
    chat.id = -20
    asyncio.run(select())
    assert msg.reply_photo.await_count == 1
    store.set_group(3, 7, -20, enabled=True)
    ctx.bot.get_chat.return_value = NS(
        id=-20, type="supergroup", username=None, active_usernames=(), linked_chat_id=None
    )
    tasks.clear()
    asyncio.run(select())
    assert msg.reply_photo.await_count == 2
    assert msg.reply_photo.await_args.kwargs["reply_markup"] == bot_module.CHOOSE_GAME


def test_unverified_or_partial_spread_is_not_shareable():
    report = project(snapshot(), "nba", "123", NOW)
    assert game_picker.halftime_poll_text(report) is not None
    report.phase = "First half so far"
    assert game_picker.halftime_poll_text(report) is None
    report.phase = "Halftime"
    for value in ("—", "-3.5 (-110)", "-2.5", "-2.5 (+1)"):
        report.teams[1].spread = value
        assert game_picker.halftime_poll_text(report) is None


def bovada_feed(away="+3.5", home="-3.5"):
    def outcome(kind, line, price):
        return {"type": kind, "status": "O", "price": {"handicap": line, "american": price}}
    event = {
        "id": "777", "live": True, "type": "GAMEEVENT", "status": "O",
        "startTime": int(datetime(2026, 12, 23, 21, tzinfo=UTC).timestamp() * 1000),
        "competitors": [{"home": False, "name": "Team 1"}, {"home": True, "name": "Team 2"}],
        "displayGroups": [{"description": "Game Lines", "markets": [
            {"description": "Point Spread", "status": "O", "period": {"abbreviation": "G"},
             "outcomes": [outcome("A", away, "-115"), outcome("H", home, "-105")]},
            {"description": "Total", "status": "O", "period": {"abbreviation": "G"},
             "outcomes": [outcome("O", "210.5", "-110"), outcome("U", "210.5", "-110")]},
            {"description": "Point Spread", "status": "O", "period": {"abbreviation": "2H"},
             "outcomes": [outcome("A", "+9.5", "-110"), outcome("H", "-9.5", "-110")]},
        ]}],
    }
    return [{"path": [{"link": "/basketball/nba"}], "events": [event]}]


def dk_off(s):
    s["pickcenter"][0]["pointSpread"] = {"away": {"live": {"odds": "OFF"}}, "home": {"live": {"odds": "OFF"}}}
    return s


def test_dk_off_at_halftime_falls_back_to_labelled_bovada_live_line(tmp_path, monkeypatch):
    s = dk_off(snapshot())
    monkeypatch.setattr(game_picker, "espn", lambda *a, **kw: s)
    monkeypatch.setattr(game_picker, "season_rows", lambda *a: [])
    monkeypatch.setattr(game_picker, "get_json", lambda *a, **kw: bovada_feed())
    _, _, poll = game_picker.first_half_card("nba", "123", tmp_path)
    assert poll.options == ("Team 1 +3.5 (-115)", "Team 2 -3.5 (-105)")
    saved = json.loads((tmp_path / "nba-123-half.json").read_text())
    assert saved["market_source"] == "Bovada live" and saved["total"].startswith("210.5")
    assert poll.description == f"Halftime: T1 2, T2 3. Bovada live · {saved['market_stamp']}."
    # A Bovada game that does not match both teams is never used.
    feed = bovada_feed()
    feed[0]["events"][0]["competitors"][1]["name"] = "Other Team"
    monkeypatch.setattr(game_picker, "get_json", lambda *a, **kw: feed)
    (tmp_path / "nba-123-half.json").unlink()
    assert game_picker.first_half_card("nba", "123", tmp_path)[2] is None


def test_blank_halftime_refresh_keeps_line_already_captured_this_break(tmp_path, monkeypatch):
    s = snapshot()
    monkeypatch.setattr(game_picker, "espn", lambda *a, **kw: s)
    monkeypatch.setattr(game_picker, "season_rows", lambda *a: [])
    _, _, first = game_picker.first_half_card("nba", "123", tmp_path)
    dk_off(s)

    def refused(*a, **kw):
        raise OSError("Bovada unavailable")
    monkeypatch.setattr(game_picker, "get_json", refused)
    _, _, again = game_picker.first_half_card("nba", "123", tmp_path)
    assert again == first and json.loads((tmp_path / "nba-123-half.json").read_text())["market_stamp"]


def test_freezer_saves_halftime_games_without_a_tap(tmp_path, monkeypatch):
    s = snapshot()
    board = {"events": [
        {"id": "123", "status": status(2, "STATUS_HALFTIME")},
        {"id": "124", "status": status(3)},
        {"id": "125", "status": status(0, "STATUS_SCHEDULED", "pre")},
    ]}
    summaries = []

    def fake(sport, endpoint, **kw):
        if endpoint == "scoreboard":
            return board if sport == "nba" else {"events": []}
        summaries.append(kw["event"])
        return s
    monkeypatch.setattr(game_picker, "espn", fake)
    assert game_picker.freeze_halftime(tmp_path, NOW) is True
    assert summaries == ["123"]
    assert json.loads((tmp_path / "nba-123-half.json").read_text())["teams"][0]["spread"] == "+2.5 (-110)"
    board["events"] = [{"id": "125", "status": status(4, "STATUS_FINAL", "post")}]
    assert game_picker.freeze_halftime(tmp_path, NOW) is False


def with_close(s, away, home):
    spread = s["pickcenter"][0]["pointSpread"]
    for side, line in (("away", away), ("home", home)):
        spread[side].update(close={"line": line, "odds": "-105"}, open={"line": "+99", "odds": "-110"})
    return s


def test_poll_and_card_name_the_pregame_favorite(tmp_path, monkeypatch):
    s = with_close(snapshot(), "+7.5", "-7.5")
    monkeypatch.setattr(game_picker, "espn", lambda *a, **k: s)
    monkeypatch.setattr(game_picker, "season_rows", lambda *a: None)
    drawn = []
    monkeypatch.setattr(game_picker, "wide_png", lambda *a: drawn.append(a) or b"png")
    _, _, poll = game_picker.first_half_card("nba", "123", tmp_path)
    assert poll.description.startswith("Halftime: T1 2, T2 3. Closing line: Team 2 -7.5. DraftKings via ESPN · ")
    assert poll.options == ("Team 1 +2.5 (-110)", "Team 2 -2.5 (-110)")
    assert drawn[0][2] == (7.5, -7.5)  # the close, never the live or opening line

    report = project(s, "nba", "123", NOW)
    report.market_source = "Bovada live"
    assert "Closing line: Team 2 -7.5 (DraftKings). Bovada live" in game_picker.halftime_poll_text(
        report, (7.5, -7.5)).description
    plain, marked = (Image.open(BytesIO(wide_png(report, None, c))) for c in (None, (7.5, -7.5)))
    assert plain.size == marked.size and plain.tobytes() != marked.tobytes()


@pytest.mark.parametrize("away,home,want", [
    ("-3", "+3", "Closing line: Team 1 -3. "), ("PK", "PK", "Closing line: pick'em. "),
    ("OFF", "OFF", ""), ("+7.5", "-7", ""), ("", "", ""),
])
def test_closing_line_is_left_out_rather_than_guessed(away, home, want):
    s = with_close(snapshot(), away, home)
    report = project(s, "nba", "123", NOW)
    assert game_picker.closing_text(report, game_picker.closing_spreads(s)) == want
    s["pickcenter"] = []
    assert game_picker.closing_spreads(s) is None


def test_poll_is_one_line_with_short_names(tmp_path, monkeypatch):
    s = snapshot()
    for c, nick in zip(s["header"]["competitions"][0]["competitors"], ("Ravens", "Bengals")):
        c["team"]["name"] = nick
    report = project(s, "nba", "123", NOW)
    away, home = report.teams
    poll = game_picker.halftime_poll_text(report)
    score = f"{away.nick} {away.points}, {home.nick} {home.points}"
    assert poll.question == f"🏀 Halftime: {score} · {home.nick} -2.5 live"
    assert poll.options == (f"{away.nick} +2.5 (-110)", f"{home.nick} -2.5 (-110)")
    report.sport = "nfl"
    away.spread, home.spread = "-3 (-110)", "+3 (-110)"
    assert game_picker.halftime_poll_text(report).question == f"🏈 Halftime: {score} · {away.nick} -3 live"
    away.spread, home.spread = "+0 (-105)", "-0 (-115)"
    assert game_picker.halftime_poll_text(report).question == f"🏈 Halftime: {score} · pick'em live"
    # A snapshot frozen before short names were kept still makes a poll, with the full names.
    away.nick = home.nick = ""
    assert game_picker.halftime_poll_text(report).options == ("Team 1 +0 (-105)", "Team 2 -0 (-115)")

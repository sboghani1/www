import json
from datetime import date
from pathlib import Path

from pell.bovada import parse_american, parse_games
from pell.espn import find_result, parse_results

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_american():
    assert parse_american("EVEN") == 100
    assert parse_american("+133") == 133
    assert parse_american("-155") == -155
    assert parse_american("") is None
    assert parse_american("+50") is None


def test_parse_games_keeps_nhl_moneylines_only():
    # The fixture also has an AHL game and the NHL Grand Salami special.
    games = parse_games(json.loads((FIXTURES / "bovada_hockey.json").read_text()))
    assert [(g.away, g.home) for g in games] == [
        ("Florida Panthers", "Philadelphia Flyers"),
        ("Edmonton Oilers", "Montreal Canadiens"),
        ("Utah Mammoth", "Colorado Avalanche"),
    ]
    panthers = games[0]
    assert (panthers.away_ml, panthers.home_ml) == (-120, 100)
    assert panthers.id == "34878597"
    assert panthers.start.isoformat() == "2026-12-15T00:00:00+00:00"
    assert (games[2].away_ml, games[2].home_ml) == (133, -155)


def test_parse_games_without_moneyline_is_off_the_board():
    payload = json.loads((FIXTURES / "bovada_hockey.json").read_text())
    event = payload[0]["events"][0]
    for group in event["displayGroups"]:
        group["markets"] = [m for m in group["markets"] if m["description"] != "Moneyline"]
    game = parse_games(payload)[0]
    assert game.away_ml is None and not game.has_line


def test_parse_results_and_match():
    results = parse_results(json.loads((FIXTURES / "espn_nhl_20261213.json").read_text()))
    assert len(results) == 4
    ducks = find_result(results, "Anaheim Ducks", "Toronto Maple Leafs")
    assert (ducks.away_score, ducks.home_score, ducks.status) == (4, 3, "final")
    # Bovada and ESPN spellings differ only in accents and punctuation.
    assert find_result(results, "Tampa Bay Lightning", "St Louis Blues") is not None
    assert find_result(results, "Toronto Maple Leafs", "Anaheim Ducks") is None


def test_postponed_is_void():
    payload = {
        "events": [
            {
                "status": {"type": {"name": "STATUS_POSTPONED", "completed": False}},
                "competitions": [
                    {
                        "competitors": [
                            {"homeAway": "home", "score": "0", "team": {"displayName": "Montréal Canadiens"}},
                            {"homeAway": "away", "score": "0", "team": {"displayName": "Edmonton Oilers"}},
                        ]
                    }
                ],
            }
        ]
    }
    result = find_result(parse_results(payload), "Edmonton Oilers", "Montreal Canadiens")
    assert result.status == "void" and result.away_score is None

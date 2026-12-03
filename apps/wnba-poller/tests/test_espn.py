from datetime import datetime, timezone

import pytest

import httpx

from wnba_poller.espn import fetch_schedule, parse_schedule, rolling_date_range


def _payload() -> dict:
    return {
        "events": [
            {
                "id": "401",
                "date": "2026-07-15T23:00:00Z",
                "status": {
                    "type": {
                        "name": "STATUS_SCHEDULED",
                        "state": "pre",
                        "completed": False,
                    }
                },
                "competitions": [
                    {
                        "competitors": [
                            {
                                "homeAway": "home",
                                "team": {"displayName": "New York Liberty"},
                            },
                            {
                                "homeAway": "away",
                                "team": {"displayName": "Atlanta Dream"},
                            },
                        ],
                        "venue": {
                            "fullName": "Barclays Center",
                            "address": {
                                "city": "Brooklyn",
                                "state": "NY",
                            },
                        },
                        "broadcasts": [
                            {"names": ["ESPN"]},
                            {"names": ["ESPN", "WNBA League Pass"]},
                        ],
                    }
                ],
            }
        ]
    }


def test_parse_espn_event_and_eastern_time() -> None:
    games = parse_schedule(_payload())

    assert len(games) == 1
    game = games[0]
    assert game.espn_event_id == "401"
    assert game.status == "scheduled"
    assert game.commence_time_utc == "2026-07-15T23:00:00Z"
    assert game.commence_time_et == "2026-07-15T19:00:00-04:00"
    assert game.away_team == "Atlanta Dream"
    assert game.home_team == "New York Liberty"
    assert game.venue == "Barclays Center, Brooklyn, NY"
    assert game.broadcast == "ESPN, WNBA League Pass"


def test_rolling_range_uses_eastern_date_and_fourteen_days() -> None:
    now = datetime(2026, 8, 5, 2, 30, tzinfo=timezone.utc)

    assert rolling_date_range(now) == ("20260804", "20260817")


def test_changed_espn_shape_fails_visibly() -> None:
    with pytest.raises(ValueError, match="events list"):
        parse_schedule({"items": []})


def test_all_malformed_events_fail_instead_of_clearing_schedule() -> None:
    with pytest.raises(ValueError, match="no parseable"):
        parse_schedule({"events": [{"id": "broken"}]})


def _final_payload(*, away_score: str = "82", home_score: str = "96") -> dict:
    return {
        "events": [
            {
                "id": "402",
                "date": "2026-08-05T23:00:00Z",
                "status": {
                    "type": {
                        "name": "STATUS_FINAL",
                        "state": "post",
                        "completed": True,
                    }
                },
                "competitions": [
                    {
                        "competitors": [
                            {
                                "homeAway": "home",
                                "team": {"displayName": "Atlanta Dream"},
                                "score": home_score,
                            },
                            {
                                "homeAway": "away",
                                "team": {"displayName": "Phoenix Mercury"},
                                "score": away_score,
                            },
                        ],
                    }
                ],
            }
        ]
    }


def test_final_game_captures_scores() -> None:
    games = parse_schedule(_final_payload())

    assert len(games) == 1
    game = games[0]
    assert game.status == "final"
    assert game.away_score == 82
    assert game.home_score == 96


def test_scheduled_game_has_no_score_even_if_espn_sends_zero() -> None:
    payload = _payload()
    for competitor in payload["events"][0]["competitions"][0]["competitors"]:
        competitor["score"] = "0"

    games = parse_schedule(payload)

    assert games[0].status == "scheduled"
    assert games[0].away_score is None
    assert games[0].home_score is None


def test_final_game_with_unparseable_score_leaves_it_none() -> None:
    games = parse_schedule(_final_payload(away_score="", home_score="TBD"))

    assert games[0].away_score is None
    assert games[0].home_score is None


def _final_payload_with_linescores() -> dict:
    payload = _final_payload(away_score="95", home_score="107")
    comp = payload["events"][0]["competitions"][0]["competitors"]
    # home Atlanta Dream: 24,30,26,27 (H1=54); away Phoenix Mercury: 22,17,28,28 (H1=39)
    comp[0]["linescores"] = [{"value": v} for v in (24, 30, 26, 27)]
    comp[1]["linescores"] = [{"value": v} for v in (22, 17, 28, 28)]
    return payload


def test_final_game_captures_quarter_box_score() -> None:
    game = parse_schedule(_final_payload_with_linescores())[0]
    assert (game.home_q1, game.home_q2, game.home_q3, game.home_q4) == (24, 30, 26, 27)
    assert (game.away_q1, game.away_q2, game.away_q3, game.away_q4) == (22, 17, 28, 28)


def test_scheduled_game_has_no_quarter_scores() -> None:
    game = parse_schedule(_payload())[0]
    assert game.away_q1 is None and game.home_q4 is None


def test_fetch_schedule_requests_one_date_at_a_time() -> None:
    # ESPN 400s every dates=START-END range since 2026-09-16.
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        dates = request.url.params["dates"]
        seen.append(dates)
        if "-" in dates:
            return httpx.Response(400)
        payload = _payload()
        if dates != "20260804":
            payload["events"] = []
        return httpx.Response(200, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    now = datetime(2026, 8, 5, 2, 30, tzinfo=timezone.utc)

    games = fetch_schedule(now=now, days=3, client=client)

    assert seen == ["20260804", "20260805", "20260806"]
    assert [game.espn_event_id for game in games] == ["401"]


def test_fetch_schedule_fails_whole_window_on_one_bad_day() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["dates"] == "20260805":
            return httpx.Response(400)
        return httpx.Response(200, json={"events": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    now = datetime(2026, 8, 5, 2, 30, tzinfo=timezone.utc)

    with pytest.raises(RuntimeError, match="HTTP 400"):
        fetch_schedule(now=now, days=3, client=client)


def test_fetch_asks_the_mirror_host_when_the_api_host_refuses(monkeypatch) -> None:
    # Since 2026-12-02 ESPN's edge answers site.api.espn.com with 403 to this
    # server while site.web.api.espn.com serves the same scoreboard.
    from wnba_poller import espn

    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "site.api.espn.com":
            return httpx.Response(403, text="Access Denied")
        return httpx.Response(200, json=_payload())

    monkeypatch.setattr(espn, "_primary_refused", False, raising=False)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    now = datetime(2026, 8, 5, 2, 30, tzinfo=timezone.utc)

    games = fetch_schedule(now=now, days=2, client=client)

    assert [game.espn_event_id for game in games] == ["401"]
    # One refusal, then the rest of the run asks the mirror first.
    assert hosts == ["site.api.espn.com", "site.web.api.espn.com", "site.web.api.espn.com"]


def test_fetch_other_errors_do_not_try_the_mirror(monkeypatch) -> None:
    from wnba_poller import espn

    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(500)

    monkeypatch.setattr(espn, "_primary_refused", False, raising=False)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    now = datetime(2026, 8, 5, 2, 30, tzinfo=timezone.utc)

    with pytest.raises(RuntimeError, match="HTTP 500"):
        fetch_schedule(now=now, days=1, client=client)
    assert hosts == ["site.api.espn.com"]

from urllib.error import HTTPError

import pytest

from live_bet import espn


def refuse(code):
    return HTTPError("https://x", code, "refused", {}, None)


class Calls(list):
    clock = None


@pytest.fixture
def calls(monkeypatch):
    seen = Calls()
    monkeypatch.setattr(espn, "_primary_refused_at", None)
    clock = [1000.0]
    monkeypatch.setattr(espn.time, "monotonic", lambda: clock[0])
    seen.clock = clock
    return seen


def test_primary_host_is_used_when_it_answers(calls, monkeypatch):
    monkeypatch.setattr(espn, "get_json", lambda url, **p: calls.append((url, p)) or {"ok": url})
    assert espn.espn("nba", "scoreboard", dates="20261225") == {
        "ok": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"}
    assert len(calls) == 1 and calls[0][1] == {"dates": "20261225"}


def test_refused_primary_falls_back_to_mirror_then_retries_later(calls, monkeypatch):
    refused = [True]

    def fake(url, **params):
        calls.append(url)
        if espn.PRIMARY_HOST in url and refused[0]:
            raise refuse(403)
        return {"host": url.split("/")[2]}

    monkeypatch.setattr(espn, "get_json", fake)
    assert espn.espn("nfl", "summary", event="1") == {"host": "site.web.api.espn.com"}
    assert espn.espn("nfl", "summary", event="1") == {"host": "site.web.api.espn.com"}
    assert [u.split("/")[2] for u in calls] == ["site.api.espn.com", "site.web.api.espn.com",
                                                "site.web.api.espn.com"]
    assert calls[1].endswith("/apis/site/v2/sports/football/nfl/summary")
    calls.clock[0] += espn.MIRROR_MEMO_S
    refused[0] = False
    assert espn.espn("nfl", "summary", event="1") == {"host": "site.api.espn.com"}


def test_other_errors_are_not_retried_on_the_mirror(calls, monkeypatch):
    def fake(url, **params):
        calls.append(url)
        raise refuse(500)

    monkeypatch.setattr(espn, "get_json", fake)
    with pytest.raises(HTTPError):
        espn.espn("nba", "summary", event="1")
    assert len(calls) == 1 and espn._primary_refused_at is None

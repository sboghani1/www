"""Public ESPN reads. Only the Half projection may reach the prompt."""
from __future__ import annotations

import gzip
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SPORTS = {"nba": "basketball/nba", "nfl": "football/nfl"}


def stamp(text: str) -> datetime:
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("timestamp needs a timezone")
    return value.astimezone(UTC)


def get_json(url, **params):
    req = Request(f"{url}?{urlencode(params)}", headers={
        "User-Agent": "LiveBetTester/0.1", "Accept": "application/json",
        "Accept-Encoding": "gzip",
    })
    with urlopen(req, timeout=15) as response:
        data = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
    return json.loads(data)


def espn(sport, endpoint, **params):
    return get_json(f"https://site.api.espn.com/apis/site/v2/sports/{SPORTS[sport]}/{endpoint}", **params)


def halftime(status):
    t = status["type"]
    return (t["state"] == "in" and status.get("period") == 2 and
            (t["name"] in ("STATUS_HALFTIME", "STATUS_END_PERIOD")
             or t.get("detail", "").lower() == "halftime"))


def completed(status):
    return status["type"].get("completed") is True and status["type"]["name"] == "STATUS_FINAL"


def sides(comp):
    teams = {c["homeAway"]: c for c in comp["competitors"]}
    return teams["away"], teams["home"]


@dataclass(frozen=True)
class Half:
    sport: str
    event: str
    start: str
    names: tuple[str, str]
    abbr: tuple[str, str]
    q1: tuple[int, int]
    q2: tuple[int, int]
    stats: tuple[tuple[str, int, int], ...]

    @property
    def scores(self):
        return tuple(a + b for a, b in zip(self.q1, self.q2))

    @property
    def story(self):
        a, h = self.scores
        lead = ("The game is tied" if a == h else
                f"{self.abbr[int(h > a)]} leads by {abs(a-h)}")
        x, y = self.q2
        quarter = ("Q2 was even." if x == y else
                   f"{self.abbr[int(y > x)]} won Q2 by {abs(x-y)}.")
        return f"{lead} at the break. {quarter}"


def drives(summary):
    data = summary.get("drives") or {}
    items = list(data.get("previous") or [])
    if data.get("current"):
        items.append(data["current"])
    return {d["id"]: d for d in items}.values()


def plays(summary, sport):
    if sport == "nba":
        return summary.get("plays") or []
    return [p for d in drives(summary) for p in d.get("plays", [])]


def break_window(summary, sport):
    """Wall clocks are verification only, never prompt inputs."""
    ps = plays(summary, sport)
    end = [stamp(p["wallclock"]) for p in ps if p.get("wallclock")
           and p["period"]["number"] == 2
           and p["type"]["text"].lower() in {"end period", "end of half", "end of quarter"}]
    restart = [stamp(p["wallclock"]) for p in ps if p.get("wallclock") and p["period"]["number"] == 3]
    return max(end, default=None), min(restart, default=None)


def quarter(c, n):
    line = c["linescores"][n]
    value = line.get("displayValue", line.get("value"))
    if not str(value).removesuffix(".0").isdigit():
        raise ValueError("missing quarter score")
    return int(float(value))


def half(summary, sport, event):
    header = summary["header"]
    if header["id"] != event or header["league"]["slug"] != sport:
        raise ValueError("ESPN event/league mismatch")
    comp = header["competitions"][0]
    status = comp["status"]
    if not (halftime(status) or completed(status) or status.get("period", 0) > 2):
        raise ValueError("first half is not complete")
    teams = sides(comp)
    if any(len(c.get("linescores", [])) < 2 for c in teams):
        raise ValueError("missing first-half quarter scores")
    q1, q2 = (tuple(quarter(c, i) for c in teams) for i in range(2))
    ids = [c["team"]["id"] for c in teams]
    rows = []
    if sport == "nba":
        made = Counter((p["team"]["id"], p["scoreValue"]) for p in plays(summary, sport)
                       if p["period"]["number"] in (1, 2) and p.get("scoringPlay") and p.get("team"))
        if all(sum(made[t, k] * k for k in (1, 2, 3)) == q1[i] + q2[i] for i, t in enumerate(ids)):
            for label, k in [("Made threes", 3), ("Made twos", 2), ("Made free throws", 1)]:
                rows.append((label, *(made[t, k] for t in ids)))
    else:
        first = [d for d in drives(summary) if d["start"]["period"]["number"] in (1, 2)]
        if (first and all((d.get("end") or {}).get("period", {}).get("number") in (1, 2)
                          and (d.get("team") or {}).get("id") in ids
                          and "yards" in d and "offensivePlays" in d for d in first)):
            for label, key in [("Drive yards", "yards"), ("Offensive plays", "offensivePlays")]:
                rows.append((label, *(sum(d[key] for d in first if d["team"]["id"] == t) for t in ids)))
    return Half(sport, event, comp["date"], tuple(c["team"]["displayName"] for c in teams),
                tuple(c["team"]["abbreviation"] for c in teams), q1, q2, tuple(rows))


def final_score(summary):
    comp = summary["header"]["competitions"][0]
    if not completed(comp["status"]):
        return None
    teams = sides(comp)
    if any(len(c.get("linescores", [])) < 4 for c in teams):
        raise ValueError("final missing regulation quarter scores")
    score = [int(c["score"]) for c in teams]
    if score != [sum(quarter(c, i) for i in range(len(c["linescores"]))) for c in teams]:
        raise ValueError("final does not reconcile with quarter scores")
    return (score, [sum(quarter(c, i) for i in range(4)) for c in teams],
            [quarter(c, 0) + quarter(c, 1) for c in teams])

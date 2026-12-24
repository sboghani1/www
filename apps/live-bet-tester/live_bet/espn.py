"""Public ESPN reads. Only the Half projection may reach the prompt."""
from __future__ import annotations

import gzip
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from urllib.error import HTTPError, URLError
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


# ESPN's edge can refuse one API host to a server (HTTP 403) while its mirror
# serves the same JSON. A refused host is skipped for MIRROR_MEMO_S, then retried.
PRIMARY_HOST, MIRROR_HOST = "site.api.espn.com", "site.web.api.espn.com"
MIRROR_MEMO_S = 600.0
_primary_refused_at = None


def espn(sport, endpoint, **params):
    global _primary_refused_at
    path = f"/apis/site/v2/sports/{SPORTS[sport]}/{endpoint}"
    if _primary_refused_at is None or time.monotonic() - _primary_refused_at >= MIRROR_MEMO_S:
        try:
            data = get_json(f"https://{PRIMARY_HOST}{path}", **params)
            _primary_refused_at = None
            return data
        except HTTPError as exc:
            if exc.code != 403:
                raise
            _primary_refused_at = time.monotonic()
    return get_json(f"https://{MIRROR_HOST}{path}", **params)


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
    stats: tuple[tuple[str, int | str, int | str], ...]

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


@lru_cache(maxsize=128)
def nfl_snapshot(event, play, team):
    if not all(str(i).isdecimal() for i in (event, play, team)):
        raise ValueError("invalid ESPN stat snapshot identity")
    path = f"/events/{event}/competitions/{event}/plays/{play}"
    url = f"https://sports.core.api.espn.com/v2/sports/football/leagues/nfl{path}/teams/{team}/statistics/1"
    data = get_json(url, lang="en", region="us")
    if (data["splits"]["name"] != "pit" or
            not data["play"]["$ref"].split("?")[0].endswith(path) or
            not data["team"]["$ref"].split("?")[0].endswith(f"/teams/{team}")):
        raise ValueError("ESPN returned a different play, team or split")
    wanted = {"passing": {"passingYards", "sacks", "interceptions"},
              "rushing": {"rushingYards"}, "general": {"fumblesLost"}}
    return {s["name"]: int(s["value"]) for group in data["splits"]["categories"]
            for s in group["stats"] if s["name"] in wanted.get(group["name"], ())
            and isinstance(s["value"], (int, float)) and float(s["value"]).is_integer()}


def nfl_team_rows(summary, ids, fetch):
    # ESPN's point-in-time totals are cumulative, but defense, offense and
    # kicking plays expose different categories. Never sum snapshots or use
    # a defensive 'sacks'/'interceptions' figure as an offensive one.
    totals = {t: {} for t in ids}
    ps = sorted((p for p in plays(summary, "nfl") if p["period"]["number"] in (1, 2)),
                key=lambda p: int(p.get("sequenceNumber", 0)), reverse=True)
    for tid, stats in totals.items():
        reads = 0
        for p in ps:
            actor = next((t for t in p.get("teamParticipants", []) if t["id"] == tid), None)
            if not actor or not (actor.get("statistics") or "pointInTime" in actor):
                continue
            desc = (p.get("type", {}).get("text", "") + " " + p.get("text", "")).lower()
            if actor["type"] != "offense" and not ("fumbl" in desc or "muff" in desc):
                continue
            snapshot = actor.get("pointInTime")
            if snapshot is None:
                if fetch is None:
                    break  # an offline summary without the extra point-in-time data
                if reads == 5:
                    logging.warning("No complete first-half NFL stats after five snapshots for team %s", tid)
                    break
                reads += 1
                try:
                    snapshot = fetch(summary["header"]["id"], p["id"], tid)
                except HTTPError as exc:
                    if exc.code in (401, 403, 429):
                        raise
                    logging.warning("NFL play %s team %s: stats unavailable: %s", p["id"], tid, exc)
                    break
                except (URLError, TimeoutError, ValueError, KeyError) as exc:
                    logging.warning("NFL play %s team %s: stats unavailable: %s", p["id"], tid, exc)
                    break
            for key, value in snapshot.items():
                stats.setdefault(key, value)
            # Do not backfill a missing offensive stat with an older total.
            if "passingYards" in snapshot or "rushingYards" in snapshot:
                break
    rows = []
    for label, keys in [("Passing yards", ("passingYards",)), ("Rushing yards", ("rushingYards",)),
                        ("Sacks taken", ("sacks",)), ("Turnovers lost", ("interceptions", "fumblesLost"))]:
        if all(all(k in totals[t] for k in keys) for t in ids):
            rows.append((label, *(sum(totals[t][k] for k in keys) for t in ids)))
    return rows


def half(summary, sport, event, *, fetch_nfl=None):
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
        first = [p for p in plays(summary, sport) if p["period"]["number"] in (1, 2)]
        made = Counter((p["team"]["id"], p["scoreValue"]) for p in first
                       if p.get("scoringPlay") and p.get("team"))
        if all(sum(made[t, k] * k for k in (1, 2, 3)) == q1[i] + q2[i] for i, t in enumerate(ids)):
            shots = [p for p in first if p.get("shootingPlay")]
            end_periods = {p["period"]["number"] for p in first if p.get("type", {}).get("text") == "End Period"}
            have_attempts = (bool(shots) and end_periods == {1, 2}
                             and all(type(p.get("shootingPlay")) is bool for p in first)
                             and all(not p.get("scoringPlay") or p["shootingPlay"] for p in first)
                             and all((p.get("team") or {}).get("id") in ids and p.get("pointsAttempted") in (1, 2, 3)
                                     and p.get("scoreValue") in (0, p["pointsAttempted"]) for p in shots))
            if have_attempts:
                attempts = Counter((p["team"]["id"], p["pointsAttempted"]) for p in shots)
                for label, values in [("Field goals", (2, 3)), ("Free throws", (1,))]:
                    rows.append((label, *(f"{sum(made[t, k] for k in values)}/{sum(attempts[t, k] for k in values)}"
                                          for t in ids)))
            for label, k in [("Made threes", 3), ("Made twos", 2)]:
                rows.append((label, *(made[t, k] for t in ids)))
            if not have_attempts:
                rows.append(("Made free throws", *(made[t, 1] for t in ids)))
    else:
        first = [d for d in drives(summary) if d["start"]["period"]["number"] in (1, 2)]
        if (first and all((d.get("end") or {}).get("period", {}).get("number") in (1, 2)
                          and (d.get("team") or {}).get("id") in ids
                          and "yards" in d and "offensivePlays" in d for d in first)):
            for label, key in [("Drive yards", "yards"), ("Offensive plays", "offensivePlays")]:
                rows.append((label, *(sum(d[key] for d in first if d["team"]["id"] == t) for t in ids)))
        rows.extend(nfl_team_rows(summary, ids, fetch_nfl))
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

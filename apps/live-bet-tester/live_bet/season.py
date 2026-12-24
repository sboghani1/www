"""Pre-tip NBA regular-season baselines, cached as compact per-game facts."""

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from .espn import espn, get_json, quarter, sides, stamp
from .first_half import EASTERN, shooting

LABELS = {"Field goals": "FG", "Three-pointers": "3PT", "Two-pointers": "2PT", "Free throws": "FT"}
METRICS = ("FG", "3PT", "2PT", "FT", "TO")
_league_lock = Lock()


def write_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        try:
            json.dump(value, f, separators=(",", ":"))
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def game_facts(s):
    hd = s["header"]
    comp = hd["competitions"][0]
    if (
        not comp["status"]["type"]["completed"]
        or hd["league"]["slug"] != "nba"
        or hd["season"]["type"] != 2
    ):
        raise ValueError("Expected a completed regular-season NBA game.")
    result = {}
    plays = s.get("plays", [])
    first = [p for p in plays if p["period"]["number"] in (1, 2)]
    for team in sides(comp):
        tid = team["team"]["id"]
        box = next((b["statistics"] for b in s["boxscore"]["teams"] if b["team"]["id"] == tid), [])
        stats = {v["name"]: v.get("displayValue", "") for v in box}
        full = {}
        for label, key in (
            ("FG", "fieldGoalsMade-fieldGoalsAttempted"),
            ("3PT", "threePointFieldGoalsMade-threePointFieldGoalsAttempted"),
            ("FT", "freeThrowsMade-freeThrowsAttempted"),
        ):
            if re.fullmatch(r"\d+[-/]\d+", stats.get(key, "")):
                full[label] = list(map(int, re.split("[-/]", stats[key])))
        if len(full) == 3:
            full["2PT"] = [a - b for a, b in zip(full["FG"], full["3PT"])]
            if not all(0 <= m <= a for m, a in full.values()) or 2 * full["2PT"][0] + 3 * full["3PT"][
                0
            ] + full["FT"][0] != int(team["score"]):
                full.clear()
        if str(stats.get("totalTurnovers", "")).isdigit():
            full["TO"] = [int(stats["totalTurnovers"])]
        prior = {}

        def period(ps):
            v = {LABELS[k]: list(pair) for k, pair in shooting(ps, tid).items()}
            v["TO"] = [
                sum(
                    p.get("shortDescription") == "Turnover" and (p.get("team") or {}).get("id") == tid
                    for p in ps
                )
            ]
            return v

        by_half, overall = period(first), period(plays)
        heaves = sum(
            p.get("shootingPlay") is True
            and (p.get("team") or {}).get("id") == tid
            and not p.get("scoringPlay")
            and "heave" in p["type"]["text"].lower()
            for p in plays
        )
        ends = {p["period"]["number"] for p in first if p["type"]["text"] == "End Period"}
        if ends == {1, 2} and (
            2 * by_half["2PT"][0] + 3 * by_half["3PT"][0] + by_half["FT"][0]
            == quarter(team, 0) + quarter(team, 1)
        ):
            for key, official in full.items():
                if (
                    overall[key] == official
                    or key in ("FG", "3PT")
                    and overall[key] == [official[0], official[1] + heaves]
                ):
                    prior[key] = by_half[key]
        result[tid] = (prior, full)
    return {"date": comp["date"], "year": hd["season"]["year"], "teams": result}


def completed_schedule(tid, year):
    sched = espn("nba", f"teams/{tid}/schedule", season=year, seasontype=2)
    if sched["season"]["year"] != year or sched["season"]["type"] != 2:
        raise ValueError("Schedule does not match the requested NBA season.")
    return sorted(
        (
            e
            for e in sched["events"]
            if e["competitions"][0]["status"]["type"].get("completed")
            and e["competitions"][0].get("type", {}).get("slug") != "commissioners-cup"
        ),
        key=lambda e: stamp(e["date"]),
    )


def cached_game(directory, year, event):
    if not event.isdecimal():
        raise ValueError("Invalid historical game ID.")
    path = directory / f"{event}.json"
    if path.exists():
        facts = json.loads(path.read_text())
    else:
        data = espn("nba", "summary", event=event)
        if data["header"]["id"] != event:
            raise ValueError("Historical game identity mismatch.")
        facts = game_facts(data)
        write_json(path, facts)
    if facts["year"] != year:
        raise ValueError("Historical season mismatch.")
    return facts


def season_totals(tid, year):
    url = f"https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/seasons/{year}/types/2/teams/{tid}/statistics"
    data = get_json(url, lang="en", region="us")
    if f"/seasons/{year}/types/2/teams/{tid}/statistics" not in data["$ref"]:
        raise ValueError("League ranking input does not match the requested team/season.")
    raw = {
        s["name"]: s["value"]
        for c in data["splits"]["categories"]
        if c["name"] in ("general", "offensive")
        for s in c["stats"]
    }

    def number(key):
        v = raw[key]
        if not isinstance(v, (int, float)) or v < 0 or int(v) != v:
            raise ValueError("Invalid cumulative NBA statistic.")
        return int(v)

    full = {
        k: [number(prefix + "Made"), number(prefix + "Attempted")]
        for k, prefix in (("FG", "fieldGoals"), ("3PT", "threePointFieldGoals"), ("FT", "freeThrows"))
    }
    full["2PT"] = [a - b for a, b in zip(full["FG"], full["3PT"])]
    full["TO"] = [number("totalTurnovers")]
    return number("gamesPlayed"), full


def mean_line(counts, games):
    return "/".join(
        str((Decimal(n) / games).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)) for n in counts
    )


def rank_totals(totals):
    """Competition ranks on unrounded rates, never makes/game or a partial league."""
    results = {tid: {} for tid in totals}
    for k in METRICS:
        rates = {}
        for tid, (games, values) in totals.items():
            numerator = values[k][0]
            divisor = games if k == "TO" else values[k][1]
            if divisor and games:
                rates[tid] = Fraction(numerator, divisor)
        if len(rates) != 30:
            continue
        ordered = sorted(rates.values(), reverse=k != "TO")
        for tid, rate in rates.items():
            games, values = totals[tid]
            results[tid][k] = [mean_line(values[k], games), ordered.index(rate) + 1]
    return results


def league_table(year, cutoff, directory):
    path = directory / f"full-game-ranks-{year}-{cutoff.date()}.json"
    with _league_lock:
        if path.exists():
            return json.loads(path.read_text())
        teams = espn("nba", "teams", limit=40)["sports"][0]["leagues"][0]["teams"]
        ids = {t["team"]["id"] for t in teams}
        if len(ids) != 30 or not all(t.isdecimal() for t in ids):
            raise ValueError("Full game ranks need the complete 30-team league.")

        def through_cutoff(tid):
            done = completed_schedule(tid, year)
            before = sum(stamp(e["date"]) < cutoff for e in done)
            games, full = season_totals(tid, year)
            if not before <= games <= len(done):
                raise ValueError("NBA schedule and season game counts disagree.")
            # ESPN's aggregates can lag the latest final. Subtract only games
            # actually included, not every game on the current scoreboard.
            for e in done[before:games]:
                box = cached_game(directory, year, e["id"])["teams"][tid][1]
                full = {k: [a - b for a, b in zip(v, box[k], strict=True)] for k, v in full.items()}
            if any(not 0 <= full[k][0] <= full[k][1] for k in LABELS.values()) or full["TO"][0] < 0:
                raise ValueError("NBA totals cannot be reconciled through the cutoff.")
            return tid, (before, full)

        with ThreadPoolExecutor(max_workers=3) as pool:
            result = rank_totals(dict(pool.map(through_cutoff, sorted(ids))))
        write_json(path, result)
        return result


def season_rows(summary, directory: Path):
    hd = summary["header"]
    comp = hd["competitions"][0]
    cutoff = stamp(comp["date"]).astimezone(EASTERN).replace(hour=0, minute=0, second=0, microsecond=0)
    year = hd["season"]["year"]
    slates = {}
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for c in sides(comp):
        tid = c["team"]["id"]
        slates[tid] = {e["id"] for e in completed_schedule(tid, year) if stamp(e["date"]) < cutoff}

    def read(event):
        facts = cached_game(directory, year, event)
        if stamp(facts["date"]) >= cutoff:
            raise ValueError("Historical game outside the pre-tip window.")
        return event, facts["teams"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        records = dict(pool.map(read, sorted(set.union(*slates.values()))))
    try:
        league = league_table(year, cutoff, directory)
    except (ValueError, KeyError, IndexError, OSError) as exc:
        logging.warning("Full game ranks unavailable for %s: %s", cutoff.date(), exc)
        league = {}
    result = []
    for tid, games in slates.items():
        values = {}
        for key in METRICS:
            for n in (0, 1):
                observed = [
                    records[e][tid][n][key] for e in games if key in records[e].get(tid, [{}, {}])[n]
                ]
                if observed:
                    numbers = mean_line((sum(v) for v in zip(*observed)), len(observed))
                else:
                    numbers = "—"
                values[key, n] = numbers
            official = league.get(tid, {}).get(key)
            values[key, 2] = "—"
            if official:
                values[key, 1], rank = official
                values[key, 2] = f"#{rank}"
        result.append((len(games), values))
    return result

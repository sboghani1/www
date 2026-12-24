"""Pre-tip NBA regular-season baselines, cached as compact per-game facts."""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile

from .espn import espn, quarter, sides, stamp
from .first_half import shooting

LABELS = {"Field goals": "FG", "Three-pointers": "3PT", "Two-pointers": "2PT", "Free throws": "FT"}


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


def season_rows(summary, directory: Path):
    hd = summary["header"]
    comp = hd["competitions"][0]
    tip = stamp(comp["date"])
    year = hd["season"]["year"]
    slates = {}
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for c in sides(comp):
        tid = c["team"]["id"]
        sched = espn("nba", f"teams/{tid}/schedule", season=year, seasontype=2)
        if sched["season"]["year"] != year or sched["season"]["type"] != 2:
            raise ValueError("Schedule does not match the requested NBA season.")
        slates[tid] = {
            e["id"]
            for e in sched["events"]
            if stamp(e["date"]) < tip and e["competitions"][0]["status"]["type"].get("completed")
        }

    def read(event):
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
        if facts["year"] != year or stamp(facts["date"]) >= tip:
            raise ValueError("Historical game outside the pre-tip window.")
        return event, facts["teams"]

    with ThreadPoolExecutor(max_workers=3) as pool:
        records = dict(pool.map(read, sorted(set.union(*slates.values()))))
    result = []
    for tid, games in slates.items():
        values = {}
        for key in ("FG", "3PT", "2PT", "FT", "TO"):
            for n in (0, 1):
                observed = [
                    records[e][tid][n][key] for e in games if key in records[e].get(tid, [{}, {}])[n]
                ]
                if observed:
                    numbers = "/".join(f"{sum(v) / len(observed):.1f}" for v in zip(*observed))
                    if len(observed) < len(games):
                        numbers += f" ({len(observed)})"
                else:
                    numbers = "—"
                values[key, n] = numbers
        result.append((len(games), values))
    return result

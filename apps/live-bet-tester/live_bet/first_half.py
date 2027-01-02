"""The data boundary for on-demand cards: project an in-progress game onto Q1/Q2."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import re
from zoneinfo import ZoneInfo

from .espn import drives, halftime, nfl_team_rows, quarter, sides

PLAYER_COLS = ("MIN", "PTS", "REB", "AST", "FG", "3PT", "FT", "TO")
PLAYER_KEYS = (
    "minutes",
    "points",
    "rebounds",
    "assists",
    "fieldGoalsMade-fieldGoalsAttempted",
    "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
    "freeThrowsMade-freeThrowsAttempted",
    "turnovers",
)
SHOTS = {"Field goals": (2, 3), "Two-pointers": (2,), "Three-pointers": (3,), "Free throws": (1,)}
TEAM_KEYS = {
    "Rebounds": "totalRebounds",
    "Offensive rebounds": "offensiveRebounds",
    "Assists": "assists",
    "Team turnovers": "totalTurnovers",
}
UNAVAILABLE = "—"
EASTERN = ZoneInfo("America/New_York")


def eastern_stamp(observed):
    return observed.astimezone(EASTERN).strftime("%b %-d, %-I:%M:%S %p %Z")


def cached_market_stamp(label, tip):
    """Old captures stored either 'HH:MM:SS UTC' or 'Mon DD, HH:MM:SS UTC'."""
    if not label.endswith(" UTC"):
        return label
    day, _, clock = label.removesuffix(" UTC").rpartition(", ")
    tip = tip.astimezone(UTC)
    observed = datetime.combine(tip.date(), datetime.strptime(clock, "%H:%M:%S").time(), UTC)
    if observed < tip:
        observed += timedelta(days=1)
    if day and observed.strftime("%b %d") != day:
        raise ValueError("Cached quote date does not match the game.")
    return eastern_stamp(observed)


class NotPlaying(ValueError):
    pass


@dataclass
class Side:
    id: str
    name: str
    abbr: str
    color: str
    q1: int
    q2: int | None
    starters: list = field(default_factory=list)
    bench: list = field(default_factory=list)
    possessions: list = field(default_factory=list)
    spread: str = UNAVAILABLE
    nick: str = ""  # "Ravens"; empty in a snapshot saved before it was kept

    @property
    def points(self):
        return self.q1 + (self.q2 or 0)

    @property
    def short(self):
        return self.nick or self.name


@dataclass
class Report:
    sport: str
    event: str
    phase: str
    teams: list[Side]
    stats: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    total: str = UNAVAILABLE
    market_stamp: str = ""
    market_source: str = "DraftKings via ESPN"


def active(status):
    return (
        status["type"]["state"] == "in"
        and not status["type"].get("completed")
        and (status.get("period") or 0) > 0
        and status["type"].get("name")
        not in ("STATUS_SUSPENDED", "STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_DELAYED")
    )


def clock_seconds(text):
    if ":" not in text:
        return float(text)
    m, s = text.split(":")
    return int(m) * 60 + float(s)


def shooting(ps, tid):
    shots = [p for p in ps if p.get("shootingPlay") and (p.get("team") or {}).get("id") == tid]
    attempts = Counter(p.get("pointsAttempted") for p in shots)
    made = Counter(p.get("scoreValue") for p in shots if p.get("scoringPlay"))
    return {
        label: (sum(made[k] for k in ks), sum(attempts[k] for k in ks)) for label, ks in SHOTS.items()
    }


def box_map(summary, tid):
    for t in summary.get("boxscore", {}).get("teams", []):
        if t["team"]["id"] == tid:
            return {s["name"]: s.get("displayValue") for s in t.get("statistics", [])}
    return {}


def _nba_players(summary, side):
    for t in summary.get("boxscore", {}).get("players", []):
        if t["team"]["id"] == side.id:
            for g in t.get("statistics", []):
                if set(PLAYER_KEYS) <= set(g.get("keys", [])):
                    return g
    return {}


def _official_players(box, side):
    pts, starters, bench = 0, [], []
    for a in box.get("athletes", []):
        if not a.get("stats") and a.get("didNotPlay") and not a.get("starter"):
            continue
        if len(a.get("stats", [])) != len(box["keys"]):
            return False
        stats = dict(zip(box["keys"], a["stats"]))
        row = [
            str(stats[k]).replace("-", "/") if k in PLAYER_KEYS[4:7] else str(stats[k])
            for k in PLAYER_KEYS
        ]
        if not row[1].isdigit():
            return False
        pts += int(row[1])
        (starters if a.get("starter") else bench).append((a["athlete"]["displayName"], row))
    if pts != side.points or len(starters) != 5:
        return False
    side.starters, side.bench = starters, bench
    return True


def _reconstruct(ps, side, box):
    """Use only roster identities/starting flags from the box; never read late player totals."""
    roster = {a["athlete"]["id"]: a for a in box.get("athletes", [])}
    five = {k for k, a in roster.items() if a.get("starter")}
    if len(five) != 5:
        return
    seen = set(five)
    lines = {k: Counter() for k in roster}
    prev = 0
    rotation_ok = True
    for p in ps:
        ids = [
            item["athlete"]["id"]
            for item in p.get("participants", [])
            if item.get("athlete", {}).get("id")
        ]
        if (p.get("team") or {}).get("id") != side.id:
            continue
        kind = p["type"]["text"]
        if kind == "Substitution":
            elapsed = p["period"]["number"] * 720 - clock_seconds(p["clock"]["displayValue"])
            if (
                len(ids) != 2
                or ids[0] not in roster
                or ids[1] not in five
                or ids[0] in five
                or elapsed < prev
            ):
                rotation_ok = False
            else:
                for k in five:
                    lines[k]["seconds"] += elapsed - prev
                prev = elapsed
                five.remove(ids[1])
                five.add(ids[0])
                seen.update(ids)
            continue
        if not ids or ids[0] not in roster:
            continue
        k = ids[0]
        seen.add(k)
        line = lines[k]
        if p.get("shootingPlay"):
            points = p["pointsAttempted"]
            # Missed qualifying heaves are team attempts, not individual attempts.
            if "heave" in kind.lower() and not p.get("scoringPlay"):
                continue
            label = "ft" if points == 1 else "fg"
            line[label + "a"] += 1
            line["3a"] += points == 3
            if p.get("scoringPlay"):
                line["pts"] += p["scoreValue"]
                line[label + "m"] += 1
                line["3m"] += points == 3
                if "assists)" in p.get("text", "").lower() and len(ids) > 1 and ids[1] in roster:
                    lines[ids[1]]["ast"] += 1
                    seen.add(ids[1])
        elif p.get("shortDescription") == "Rebound":
            line["reb"] += 1
        elif p.get("shortDescription") == "Turnover":
            line["to"] += 1
    if sum(v["pts"] for v in lines.values()) != side.points:
        return
    for k in five:
        lines[k]["seconds"] += 1440 - prev
    for k, a in roster.items():
        ls = lines[k]
        if k not in seen and not ls["seconds"]:
            continue
        row = [
            f"{int(ls['seconds']) // 60}:{int(ls['seconds']) % 60:02d}" if rotation_ok else UNAVAILABLE,
            ls["pts"],
            ls["reb"],
            ls["ast"],
            f"{ls['fgm']}/{ls['fga']}",
            f"{ls['3m']}/{ls['3a']}",
            f"{ls['ftm']}/{ls['fta']}",
            ls["to"],
        ]
        (side.starters if a.get("starter") else side.bench).append((a["athlete"]["displayName"], row))


def _basketball(report, summary, first_only, full_half):
    ps = sorted(
        (p for p in summary.get("plays", []) if p["period"]["number"] in (1, 2)),
        key=lambda p: int(p.get("sequenceNumber", 0)),
    )
    periods = {p["period"]["number"] for p in ps if p["type"]["text"] == "End Period"}
    good_plays = (
        bool(ps)
        and (not full_half or periods == {1, 2})
        and all(
            type(p.get("shootingPlay")) is bool
            and (
                not p["shootingPlay"]
                or (p.get("pointsAttempted") in (1, 2, 3) and (p.get("team") or {}).get("id"))
            )
            for p in ps
        )
    )
    metrics = []
    for team in report.teams:
        sh = shooting(ps, team.id)
        matches = (
            2 * sh["Two-pointers"][0] + 3 * sh["Three-pointers"][0] + sh["Free throws"][0] == team.points
        )
        table = {}
        if matches and good_plays:
            table.update({k: f"{m}/{a}" for k, (m, a) in sh.items()})
        bx = box_map(summary, team.id) if first_only else {}
        if first_only:
            table.update({label: bx[key] for label, key in TEAM_KEYS.items() if bx.get(key) is not None})
            if not table.get("Field goals"):
                # Live team box may arrive before the full set of plays.
                for label, key in zip(
                    ("Field goals", "Three-pointers", "Free throws"), PLAYER_KEYS[4:7]
                ):
                    if re.fullmatch(r"\d+[-/]\d+", str(bx.get(key, ""))):
                        table[label] = bx[key].replace("-", "/")
                if {"Field goals", "Three-pointers"} <= table.keys():
                    fg, th = (
                        list(map(int, table[k].split("/"))) for k in ("Field goals", "Three-pointers")
                    )
                    table["Two-pointers"] = f"{fg[0] - th[0]}/{fg[1] - th[1]}"
        elif matches and good_plays:
            own = [p for p in ps if (p.get("team") or {}).get("id") == team.id]
            table.update(
                {
                    "Rebounds": sum(
                        p.get("shortDescription") == "Rebound" and bool(p.get("participants"))
                        for p in own
                    ),
                    "Offensive rebounds": sum(
                        p["type"]["text"] == "Offensive Rebound" and bool(p.get("participants"))
                        for p in own
                    ),
                    "Assists": sum(
                        p.get("scoringPlay") is True and "assists)" in p.get("text", "").lower()
                        for p in own
                    ),
                    "Team turnovers": sum(p.get("shortDescription") == "Turnover" for p in own),
                }
            )
        metrics.append(table)
        player_box = _nba_players(summary, team)
        if first_only and _official_players(player_box, team):
            continue
        if good_plays and full_half and matches:
            _reconstruct(ps, team, player_box)
    for key in (*SHOTS, *TEAM_KEYS):
        report.stats.append((key, *(m.get(key, UNAVAILABLE) for m in metrics)))
    if not first_only:
        report.notes.append(
            "From Q1/Q2 plays; MIN is reconstructed rotation time (m:ss). No later box totals."
        )


def _football(report, summary, fetch_nfl):
    ids = [t.id for t in report.teams]
    totals = []
    results = {
        "DOWNS": "Turnover on downs",
        "FG": "Made FG",
        "TD": "Touchdown",
        "INT": "Interception",
        "FUMBLE": "Fumble lost",
        "PUNT": "Punt",
        "END OF HALF": "End of half",
    }
    for team in report.teams:
        ds = [
            d
            for d in drives(summary)
            if (d.get("team") or {}).get("id") == team.id
            and d["start"]["period"]["number"] in (1, 2)
            and (d.get("end") or {}).get("period", {}).get("number") in (1, 2)
            and all(p["period"]["number"] in (1, 2) for p in d.get("plays", []))
        ]
        elapsed = []
        for n, d in enumerate(ds, 1):
            clock = (d.get("timeElapsed") or {}).get("displayValue", UNAVAILABLE)
            if re.fullmatch(r"\d+:[0-5]\d", clock):
                elapsed.append(int(clock_seconds(clock)))
            result = results.get(d.get("result")) or d.get("displayResult") or "In progress"
            team.possessions.append(
                [n, clock, d.get("offensivePlays", UNAVAILABLE), d.get("yards", UNAVAILABLE), result]
            )
        sums = [
            sum(d[k] for d in ds) if ds and all(isinstance(d.get(k), int) for d in ds) else UNAVAILABLE
            for k in ("yards", "offensivePlays")
        ]
        top = sum(elapsed)
        totals.append(
            [
                f"{top // 60}:{top % 60:02d}" if ds and len(ds) == len(elapsed) else UNAVAILABLE,
                len(ds) if ds else UNAVAILABLE,
                *sums,
            ]
        )
    report.stats.extend(
        zip(("Time of possession", "Possessions", "Drive yards", "Offensive plays"), *totals)
    )
    report.stats.extend(nfl_team_rows(summary, ids, fetch_nfl))


def _markets(report, summary, observed):
    o = next(
        (o for o in summary.get("pickcenter", []) if o.get("provider", {}).get("name") == "DraftKings"),
        {},
    )

    def quote(market, side):
        q = o.get(market, {}).get(side, {}).get("live") or {}
        v, price = str(q.get("line", "")).lstrip("oOuU"), str(q.get("odds", ""))
        if (
            not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", v)
            or not re.fullmatch(r"[+-]?\d+", price)
            or abs(int(price)) < 100
        ):
            return None
        return float(v), int(price)

    spread = [quote("pointSpread", k) for k in ("away", "home")]
    totals = [quote("total", k) for k in ("over", "under")]
    if all(spread) and spread[0][0] == -spread[1][0]:
        for team, (v, price) in zip(report.teams, spread):
            team.spread = f"{v:+g} ({price:+d})"
    if all(totals) and totals[0][0] == totals[1][0] > 0:
        report.total = f"{totals[0][0]:g}   Over {totals[0][1]:+d} / Under {totals[1][1]:+d}"
    if report.total != UNAVAILABLE or report.teams[0].spread != UNAVAILABLE:
        report.market_stamp = eastern_stamp(observed)


def project(summary, sport, event, observed: datetime, *, fetch_nfl=None):
    hd = summary["header"]
    if hd["id"] != event or hd["league"]["slug"] != sport:
        raise ValueError("ESPN event or league mismatch.")
    comp = hd["competitions"][0]
    status = comp["status"]
    if not active(status):
        raise NotPlaying("That game is no longer in progress.")
    p = status["period"]
    at_break = halftime(status)
    complete = at_break or p > 2
    phase = (
        "Halftime" if complete else f"First half so far · Q{p} {status.get('displayClock', '')}".strip()
    )
    teams = []
    for n, c in enumerate(sides(comp)):
        tm = c["team"]
        if len(c.get("linescores") or []) < min(p, 2):
            raise ValueError("First-half quarter scores are not available yet.")
        color = tm.get("color", "")
        teams.append(
            Side(
                tm["id"],
                tm["displayName"],
                tm["abbreviation"],
                "#" + color if re.fullmatch(r"[0-9A-Fa-f]{6}", color) else ("#095992", "#872d43")[n],
                quarter(c, 0),
                quarter(c, 1) if p >= 2 else None,
                nick=tm.get("name", ""),
            )
        )
    report = Report(sport, event, phase, teams)
    if complete:
        a, b = (t.points for t in teams)
        report.notes.append(
            "Tied at the break."
            if a == b
            else f"{teams[int(b > a)].abbr} led by {abs(a - b)} at the break."
        )
    else:
        report.notes.append(f"Incomplete first half. Observed {eastern_stamp(observed)}.")
    if sport == "nba":
        in_first = (
            p <= 2
            and not any(x["period"]["number"] > 2 for x in summary.get("plays", []))
            and all(t.points == int(c["score"]) for t, c in zip(teams, sides(comp)))
        )
        _basketball(report, summary, in_first, complete)
    else:
        _football(report, summary, fetch_nfl)
    if at_break and not any(
        x["period"]["number"] > 2
        for x in (
            summary.get("plays", [])
            if sport == "nba"
            else [p for d in drives(summary) for p in d.get("plays", [])]
        )
    ):
        _markets(report, summary, observed)
    return report

"""Live-only NBA/NFL menu and on-demand first-half image, without any bet or send action."""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .espn import SPORTS, espn, halftime, nfl_snapshot, plays, sides
from .first_half import Report, Side, active, project
from .season import season_rows, write_json
from .wide_card import wide_png

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
FEED_ERRORS = (OSError, ValueError, IndexError, KeyError)


@dataclass(frozen=True)
class Game:
    sport: str
    event: str
    label: str
    start: str


@dataclass(frozen=True)
class PollText:
    question: str
    description: str
    options: tuple[str, str]


def halftime_poll_text(report):
    """Freeze the two prices from the very same projection used to render the photo."""
    if report.phase != "Halftime" or not report.market_stamp:
        return None
    away, home = report.teams
    pattern = r"([+-]\d+(?:\.\d+)?) \(([+-]\d+)\)"
    a, h = (re.fullmatch(pattern, t.spread) for t in (away, home))
    if not a or not h or float(a[1]) != -float(h[1]) or min(abs(int(a[2])), abs(int(h[2]))) < 100:
        return None
    return PollText(
        f"{away.name} at {home.name} · Which full-game spread would you take at halftime?",
        f"Halftime: {away.abbr} {away.points}, {home.abbr} {home.points}. "
        f"DraftKings via ESPN · {report.market_stamp}. Practice only; no wager. "
        "Votes are visible to other voters and recorded by the bot. You can change your vote.",
        (f"Option 1 - {away.name} {away.spread}", f"Option 2 - {home.name} {home.spread}"),
    )


def live_games(now=None):
    now = (now or datetime.now(UTC)).astimezone(ET)
    dates = [now.date()]
    if now.hour < 6:
        dates.insert(0, now.date() - timedelta(days=1))
    jobs = [(sport, date) for sport in SPORTS for date in dates]

    def slate(job):
        sport, date = job
        result = []
        for e in espn(sport, "scoreboard", dates=date.strftime("%Y%m%d"))["events"]:
            status = e["status"]
            if active(status):
                away, home = sides(e["competitions"][0])
                # Never show Q3/Q4 scores even in the selection menu.
                label = (
                    f"{sport.upper()} · {away['team']['abbreviation']} @ {home['team']['abbreviation']}"
                )
                detail = status["type"].get("shortDetail") or f"Q{status['period']}"
                result.append(Game(sport, e["id"], f"{label} · {detail}", e["date"]))
        return result

    found, warnings = {}, []
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        for (sport, date), future in [(j, pool.submit(slate, j)) for j in jobs]:
            try:
                for game in future.result():
                    found[game.sport, game.event] = game
            except FEED_ERRORS as exc:
                log.warning("Game picker scoreboard %s %s: %s", sport, date, exc)
                warnings.append(f"{sport.upper()} scoreboard unavailable for {date:%b %d}.")
    return sorted(found.values(), key=lambda g: (g.start, g.sport, g.event)), warnings


def first_half_card(sport, event, cache_dir: Path):
    if sport not in SPORTS or not re.fullmatch("[0-9]{1,18}", event):
        raise ValueError("Invalid sport or ESPN game ID.")
    s = espn(sport, "summary", event=event)
    now = datetime.now(UTC)
    # project() checks identity and live state on every click, even on a cache hit.
    report = project(s, sport, event, now, fetch_nfl=nfl_snapshot)
    c = s["header"]["competitions"][0]
    frozen = cache_dir / f"{sport}-{event}-half.json"
    at_break = halftime(c["status"]) and not any(p["period"]["number"] > 2 for p in plays(s, sport))
    if at_break:
        write_json(frozen, asdict(report))
    elif c["status"]["period"] > 2 and frozen.exists():
        data = json.loads(frozen.read_text())
        data["teams"] = [Side(**t) for t in data["teams"]]
        saved = Report(**data)
        if (
            saved.sport == sport
            and saved.event == event
            and saved.phase == "Halftime"
            and [(t.id, t.q1, t.q2) for t in saved.teams] == [(t.id, t.q1, t.q2) for t in report.teams]
        ):
            # A partial halftime feed can contain a genuine quote but not the
            # players yet. Retain verified fields without hiding useful Q1/Q2 reconstruction.
            if sport == "nba":
                for t, rebuilt in zip(saved.teams, report.teams):
                    if not t.starters and rebuilt.starters:
                        t.starters, t.bench = rebuilt.starters, rebuilt.bench
                        saved.notes = report.notes
                rebuilt_rows = {label: (a, b) for label, a, b in report.stats}
                saved.stats = [
                    (
                        label,
                        *(
                            val if val != "—" else rebuilt_rows.get(label, ("—", "—"))[i]
                            for i, val in enumerate((a, b))
                        ),
                    )
                    for label, a, b in saved.stats
                ]
            report = saved
    baseline = None
    if sport == "nba":
        try:
            baseline = season_rows(s, cache_dir / "regular-season")
        except FEED_ERRORS as exc:
            log.warning("NBA %s: season baseline unavailable: %s", event, exc)
    caption = f"{' at '.join(t.name for t in report.teams)} · {report.phase}\n" + " · ".join(
        f"{t.abbr} {t.points}" for t in report.teams
    )
    return wide_png(report, baseline), caption, halftime_poll_text(report)

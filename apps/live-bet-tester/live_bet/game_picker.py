"""Live-only NBA/NFL menu and on-demand first-half image, without any bet or send action."""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from .espn import SPORTS, espn, get_json, halftime, nfl_snapshot, plays, sides, stamp
from .first_half import EASTERN, Report, Side, active, cached_market_stamp, eastern_stamp, project
from .markets import bovada, matches
from .season import season_rows, write_json
from .wide_card import wide_png

log = logging.getLogger(__name__)
EMOJI = {"nfl": "🏈", "nba": "🏀"}
FEED_ERRORS = (OSError, ValueError, IndexError, KeyError)
BOVADA = "https://www.bovada.lv/services/sports/event/v2/events/A/description/"
# The league path is often empty on Bovada's CDN; the sport feed carries every league.
BOVADA_FEEDS = {"nfl": ("football", "/football/nfl"), "nba": ("basketball", "/basketball/nba")}


@dataclass(frozen=True)
class Game:
    sport: str
    event: str
    label: str
    start: str


@dataclass(frozen=True)
class PollText:
    """The group sees the question and options; the description stays with the saved draft."""

    question: str
    description: str
    options: tuple[str, str]


def closing_spreads(summary):
    """DraftKings' pregame closing spread as (away, home), or None. ESPN keeps it beside the
    live line for the whole game; only games in progress get here, so it can't still move."""
    book = next(
        (o for o in summary.get("pickcenter", []) if o.get("provider", {}).get("name") == "DraftKings"), {}
    )
    spread = book.get("pointSpread") or {}
    lines = [str(((spread.get(k) or {}).get("close") or {}).get("line", "")) for k in ("away", "home")]
    lines = ["0" if v.upper() in ("PK", "EVEN") else v for v in lines]
    if not all(re.fullmatch(r"[+-]?\d+(?:\.\d+)?", v) for v in lines) or float(lines[0]) != -float(lines[1]):
        return None
    return float(lines[0]), float(lines[1])


def closing_text(report, closing):
    """'Closing line: Detroit Lions -7.5. ', the pregame favorite; empty when unknown."""
    if not closing:
        return ""
    favorite = min(zip(closing, report.teams), key=lambda c: c[0])
    line = f"{favorite[1].name} {favorite[0]:+g}" if favorite[0] else "pick'em"
    book = "" if report.market_source.startswith("DraftKings") else " (DraftKings)"
    return f"Closing line: {line}{book}. "


def halftime_poll_text(report, closing=None):
    """Freeze the two prices from the very same projection used to render the photo."""
    if report.phase != "Halftime" or not report.market_stamp:
        return None
    away, home = report.teams
    pattern = r"([+-]\d+(?:\.\d+)?) \(([+-]\d+)\)"
    a, h = (re.fullmatch(pattern, t.spread) for t in (away, home))
    if not a or not h or float(a[1]) != -float(h[1]) or min(abs(int(a[2])), abs(int(h[2]))) < 100:
        return None
    favorite, line = min(((away, float(a[1])), (home, float(h[1]))), key=lambda side: side[1])
    return PollText(
        f"{EMOJI[report.sport]} Halftime: {away.short} {away.points}, {home.short} {home.points} · "
        + (f"{favorite.short} {line:+g} live" if line else "pick'em live"),
        f"Halftime: {away.abbr} {away.points}, {home.abbr} {home.points}. "
        f"{closing_text(report, closing)}{report.market_source} · {report.market_stamp}.",
        (f"{away.short} {away.spread}", f"{home.short} {home.spread}"),
    )


def live_games(now=None):
    now = (now or datetime.now(UTC)).astimezone(EASTERN)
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


def bovada_halftime(report, summary, observed):
    """Bovada's live full-game spread/total, when DraftKings has no open line on ESPN at halftime."""
    path, league = BOVADA_FEEDS[report.sport]
    blocks = get_json(BOVADA + path, lang="en", liveOnly="true")
    if not isinstance(blocks, list):
        raise ValueError("unexpected Bovada response; expected league blocks")
    comp = summary["header"]["competitions"][0]
    game = SimpleNamespace(names=tuple(c["team"]["displayName"] for c in sides(comp)), start=comp["date"])
    hits = [e for b in blocks if b["path"][0]["link"] == league for e in b["events"] if matches(e, game)]
    if len(hits) != 1:
        raise ValueError("no unique matching live Bovada event")
    choices = {(c.market, c.side): c for c in bovada(hits[0], game, observed).choices if c.period == "game"}
    if ("spread", "away") not in choices and ("total", "over") not in choices:
        raise ValueError("no open Bovada full-game spread or total")
    if ("spread", "away") in choices:
        for team, side in zip(report.teams, ("away", "home")):
            c = choices["spread", side]
            team.spread = f"{c.line:+g} ({c.price:+d})"
    if ("total", "over") in choices:
        o, u = choices["total", "over"], choices["total", "under"]
        report.total = f"{o.line:g}   Over {o.price:+d} / Under {u.price:+d}"
    report.market_stamp, report.market_source = eastern_stamp(observed), "Bovada live"


def frozen_break(frozen: Path, report):
    """The saved halftime report for this very break (same game, teams and Q1/Q2), if any."""
    if not frozen.exists():
        return None
    data = json.loads(frozen.read_text())
    data["teams"] = [Side(**t) for t in data["teams"]]
    saved = Report(**data)
    if (
        saved.sport == report.sport
        and saved.event == report.event
        and saved.phase == "Halftime"
        and [(t.id, t.q1, t.q2) for t in saved.teams] == [(t.id, t.q1, t.q2) for t in report.teams]
    ):
        return saved
    return None


def halftime_snapshot(sport, event, cache_dir: Path):
    """Project the first half; at the break, freeze it with the best verified halftime line."""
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
        if not report.market_stamp:
            # DraftKings often shows its live line as OFF for part of the break.
            try:
                bovada_halftime(report, s, now)
            except FEED_ERRORS as exc:
                log.info("%s %s: no Bovada halftime line: %s", sport.upper(), event, exc)
        if not report.market_stamp:
            # Never replace a line already captured during this break with a blank one.
            saved = frozen_break(frozen, report)
            if saved and saved.market_stamp:
                for t, old in zip(report.teams, saved.teams):
                    t.spread = old.spread
                report.total, report.market_stamp = saved.total, saved.market_stamp
                report.market_source = saved.market_source
        write_json(frozen, asdict(report))
    elif c["status"]["period"] > 2:
        saved = frozen_break(frozen, report)
        if saved:
            saved.market_stamp = cached_market_stamp(saved.market_stamp, stamp(c["date"]))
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
    return s, report


def freeze_halftime(cache_dir: Path, now=None):
    """Freeze every game now at halftime, so a card opened later in the game keeps its line.
    Returns whether any game is in progress (the caller polls faster then)."""
    now = (now or datetime.now(UTC)).astimezone(EASTERN)
    dates = [now.date()] if now.hour >= 6 else [now.date() - timedelta(days=1), now.date()]
    busy = False
    for sport in SPORTS:
        for date in dates:
            try:
                events = espn(sport, "scoreboard", dates=date.strftime("%Y%m%d"))["events"]
            except FEED_ERRORS as exc:
                log.warning("Halftime freeze scoreboard %s %s: %s", sport, date, exc)
                continue
            for e in events:
                busy = busy or active(e["status"])
                if not halftime(e["status"]):
                    continue
                try:
                    _, report = halftime_snapshot(sport, e["id"], cache_dir)
                    log.info("Halftime %s %s: %s %s", sport.upper(), e["id"],
                             report.market_source if report.market_stamp else "no line",
                             [t.spread for t in report.teams])
                except FEED_ERRORS as exc:
                    log.warning("Halftime freeze %s %s: %s", sport.upper(), e["id"], exc)
    return busy


def first_half_card(sport, event, cache_dir: Path):
    s, report = halftime_snapshot(sport, event, cache_dir)
    baseline = None
    if sport == "nba":
        try:
            baseline = season_rows(s, cache_dir / "regular-season")
        except FEED_ERRORS as exc:
            log.warning("NBA %s: season baseline unavailable: %s", event, exc)
    caption = f"{' at '.join(t.name for t in report.teams)} · {report.phase}\n" + " · ".join(
        f"{t.abbr} {t.points}" for t in report.teams
    )
    closing = closing_spreads(s)
    return wide_png(report, baseline, closing), caption, halftime_poll_text(report, closing)

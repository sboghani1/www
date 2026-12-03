from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import httpx

from .models import (
    ET,
    ScheduleGame,
    eastern_timestamp,
    parse_timestamp,
    utc_timestamp,
)

ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/"
    "basketball/wnba/scoreboard"
)
# ESPN's edge can refuse one API host to a server (HTTP 403 "Access Denied")
# while its mirror host serves the same JSON (this box since 2026-12-02).
ESPN_PRIMARY_HOST = "site.api.espn.com"
ESPN_MIRROR_HOST = "site.web.api.espn.com"
_primary_refused = False  # this run asks the mirror first once refused


def rolling_date_range(
    now: datetime,
    *,
    days: int = 14,
) -> tuple[str, str]:
    if days <= 0:
        raise ValueError("days must be positive")
    start = now.astimezone(ET).date()
    end = start + timedelta(days=days - 1)
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def _status(event: dict[str, Any]) -> str:
    status_type = event.get("status", {}).get("type", {})
    if status_type.get("completed"):
        return "final"
    state = str(status_type.get("state", "")).lower()
    if state == "in":
        return "in_progress"
    if state == "post":
        return "final"
    if state == "pre":
        return "scheduled"
    name = str(status_type.get("name", "")).lower()
    return name.removeprefix("status_") or "unknown"


def _venue(competition: dict[str, Any]) -> str:
    venue = competition.get("venue") or {}
    parts = [str(venue.get("fullName") or venue.get("shortName") or "")]
    address = venue.get("address") or {}
    city = str(address.get("city") or "")
    state = str(address.get("state") or "")
    locality = ", ".join(part for part in (city, state) if part)
    if locality:
        parts.append(locality)
    return ", ".join(part for part in parts if part)


def _score(competitor: dict[str, Any]) -> int | None:
    raw = competitor.get("score")
    if raw in (None, ""):
        return None
    try:
        return int(str(raw))
    except ValueError:
        return None


def _period_scores(competitor: dict[str, Any]) -> list[int]:
    """Per-quarter points from a competitor's ESPN linescores, in order."""
    out: list[int] = []
    for entry in competitor.get("linescores") or []:
        raw = entry.get("value") if isinstance(entry, dict) else entry
        try:
            out.append(int(float(raw)))
        except (TypeError, ValueError):
            break
    return out


def _broadcast(competition: dict[str, Any]) -> str:
    names: list[str] = []
    for item in competition.get("broadcasts") or []:
        for name in item.get("names") or []:
            value = str(name)
            if value and value not in names:
                names.append(value)
    return ", ".join(names)


def parse_schedule(payload: dict[str, Any]) -> list[ScheduleGame]:
    events = payload.get("events")
    if not isinstance(events, list):
        raise ValueError("ESPN response is missing an events list")

    games: list[ScheduleGame] = []
    malformed = 0
    for event in events:
        try:
            competitions = event.get("competitions") or []
            if not competitions:
                raise ValueError("missing competition")
            competition = competitions[0]
            competitors = competition.get("competitors") or []
            if len(competitors) != 2:
                raise ValueError("expected two competitors")

            teams: dict[str, str] = {}
            scores: dict[str, int | None] = {}
            periods: dict[str, list[int]] = {"away": [], "home": []}
            for competitor in competitors:
                side = str(competitor.get("homeAway") or "")
                team = competitor.get("team") or {}
                name = str(
                    team.get("displayName") or team.get("name") or ""
                )
                if side in {"away", "home"} and name:
                    teams[side] = name
                    scores[side] = _score(competitor)
                    periods[side] = _period_scores(competitor)
            if set(teams) != {"away", "home"}:
                raise ValueError("missing home or away team")

            commence = parse_timestamp(str(event["date"]))
            event_id = str(event["id"])
            if not event_id:
                raise ValueError("missing event id")
            status = _status(event)
            # Only a completed game has a meaningful final score. This
            # poller never tracks in-play/live scores, so a "scheduled" or
            # "in_progress" score (often "0" or absent) is deliberately
            # dropped rather than stored as if it were final.
            final = status == "final"

            def _q(side: str, index: int) -> int | None:
                run = periods.get(side) or []
                return run[index] if final and len(run) > index else None

            games.append(
                ScheduleGame(
                    espn_event_id=event_id,
                    status=status,
                    commence_time_utc=utc_timestamp(commence),
                    commence_time_et=eastern_timestamp(commence),
                    away_team=teams["away"],
                    home_team=teams["home"],
                    venue=_venue(competition),
                    broadcast=_broadcast(competition),
                    away_score=scores.get("away") if final else None,
                    home_score=scores.get("home") if final else None,
                    away_q1=_q("away", 0),
                    away_q2=_q("away", 1),
                    away_q3=_q("away", 2),
                    away_q4=_q("away", 3),
                    home_q1=_q("home", 0),
                    home_q2=_q("home", 1),
                    home_q3=_q("home", 2),
                    home_q4=_q("home", 3),
                )
            )
        except (KeyError, TypeError, ValueError):
            malformed += 1

    if events and malformed == len(events):
        raise ValueError("ESPN response contained no parseable WNBA events")
    return sorted(games, key=lambda game: game.commence_time_utc)


def _fetch_for_date_query(
    date_query: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 20,
) -> list[ScheduleGame]:
    owns_client = client is None
    if client is None:
        client = httpx.Client(timeout=timeout)
    try:
        global _primary_refused
        mirror = ESPN_SCOREBOARD_URL.replace(
            f"//{ESPN_PRIMARY_HOST}/", f"//{ESPN_MIRROR_HOST}/", 1
        )
        urls = (
            [mirror, ESPN_SCOREBOARD_URL]
            if _primary_refused
            else [ESPN_SCOREBOARD_URL, mirror]
        )
        for index, url in enumerate(urls):
            try:
                response = client.get(
                    url,
                    params={"dates": date_query, "limit": "500"},
                    headers={"User-Agent": "wnba-poller/0.1"},
                )
            except httpx.HTTPError as exc:
                raise RuntimeError("ESPN schedule request failed") from exc
            if response.status_code == 403 and index + 1 < len(urls):
                if url == ESPN_SCOREBOARD_URL:
                    _primary_refused = True
                continue
            if url == ESPN_SCOREBOARD_URL and 200 <= response.status_code < 300:
                _primary_refused = False
            break
        if not 200 <= response.status_code < 300:
            raise RuntimeError(
                f"ESPN schedule request returned HTTP {response.status_code}"
            )
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("ESPN response must be a JSON object")
        return parse_schedule(payload)
    finally:
        if owns_client:
            client.close()


def fetch_schedule(
    *,
    now: datetime,
    days: int = 14,
    client: httpx.Client | None = None,
    timeout: float = 20,
) -> list[ScheduleGame]:
    """Fetch the rolling window one Eastern date per request.

    ESPN's WNBA scoreboard answers every `dates=START-END` range with HTTP 400
    since 2026-09-16 (single dates still work), so the window is fetched day
    by day on one client and merged. Any failed day fails the whole sync, as
    the range request did, so a partial window never reaches the Sheet.
    """
    if days <= 0:
        raise ValueError("days must be positive")
    start = now.astimezone(ET).date()
    owns_client = client is None
    if client is None:
        client = httpx.Client(timeout=timeout)
    try:
        by_event: dict[str, ScheduleGame] = {}
        for offset in range(days):
            day = (start + timedelta(days=offset)).strftime("%Y%m%d")
            for game in _fetch_for_date_query(day, client=client):
                by_event[game.espn_event_id] = game
    finally:
        if owns_client:
            client.close()
    return sorted(by_event.values(), key=lambda game: game.commence_time_utc)


def fetch_scores_for_date(
    date: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 20,
) -> list[ScheduleGame]:
    """Fetch ESPN's scoreboard for one specific Eastern date (YYYYMMDD).

    Used to backfill final scores for games that have already aged out of
    the forward-looking rolling window `fetch_schedule` covers.
    """
    if not re.fullmatch(r"\d{8}", date):
        raise ValueError("date must be an 8-digit YYYYMMDD string")
    return _fetch_for_date_query(date, client=client, timeout=timeout)

"""NHL moneylines from Bovada's public feed (no key, no credits).

The league path (``/hockey/nhl``) can be served as a stale empty CDN copy, as
seen for ``/basketball/nba``, so this reads the ``/hockey`` sport feed and
keeps the ``/hockey/nhl`` block.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from .models import Game, team_key


log = logging.getLogger(__name__)

FEED_URL = (
    "https://www.bovada.lv/services/sports/event/v2/events/A/description/hockey"
)
FEED_PARAMS = {"marketFilterId": "def", "preMatchOnly": "true", "lang": "en"}
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
}
LEAGUE_LINK = "/hockey/nhl"
# The NHL block also carries specials such as the "NHL Grand Salami" (listed
# as "Away Goals @ Home Goals"), so only real teams make a game.
NHL_TEAMS = frozenset(
    team_key(name)
    for name in (
        "Anaheim Ducks", "Boston Bruins", "Buffalo Sabres", "Calgary Flames",
        "Carolina Hurricanes", "Chicago Blackhawks", "Colorado Avalanche",
        "Columbus Blue Jackets", "Dallas Stars", "Detroit Red Wings",
        "Edmonton Oilers", "Florida Panthers", "Los Angeles Kings",
        "Minnesota Wild", "Montreal Canadiens", "Nashville Predators",
        "New Jersey Devils", "New York Islanders", "New York Rangers",
        "Ottawa Senators", "Philadelphia Flyers", "Pittsburgh Penguins",
        "San Jose Sharks", "Seattle Kraken", "St. Louis Blues",
        "Tampa Bay Lightning", "Toronto Maple Leafs", "Utah Mammoth",
        "Vancouver Canucks", "Vegas Golden Knights", "Washington Capitals",
        "Winnipeg Jets",
    )
)


def parse_american(value: Any) -> int | None:
    text = str(value or "").strip().upper()
    if text == "EVEN":
        return 100
    try:
        price = int(text.lstrip("+"))
    except ValueError:
        return None
    return price if abs(price) >= 100 else None


def _moneyline(event: dict[str, Any]) -> dict[str, int]:
    for group in event.get("displayGroups") or []:
        for market in group.get("markets") or []:
            if (
                str(market.get("description", "")).casefold() != "moneyline"
                or str((market.get("period") or {}).get("description", "")).casefold()
                != "game"
            ):
                continue
            prices = {}
            for outcome in market.get("outcomes") or []:
                price = parse_american((outcome.get("price") or {}).get("american"))
                if price is not None:
                    prices[str(outcome.get("description", ""))] = price
            return prices
    return {}


def parse_games(payload: Any) -> list[Game]:
    """NHL games not yet started, ordered by start time."""
    if not isinstance(payload, list):
        raise ValueError("Bovada response is not a list of league blocks")
    games: list[Game] = []
    for block in payload:
        path = block.get("path") or []
        if not path or path[0].get("link") != LEAGUE_LINK:
            continue
        for event in block.get("events") or []:
            try:
                if event.get("live"):
                    continue
                teams = {
                    bool(c.get("home")): str(c["name"])
                    for c in event.get("competitors") or []
                }
                away, home = teams[False], teams[True]
                if team_key(away) not in NHL_TEAMS or team_key(home) not in NHL_TEAMS:
                    log.debug("Skipping non-game NHL event %s: %s", event.get("id"), event.get("description"))
                    continue
                prices = _moneyline(event)
                games.append(
                    Game(
                        id=str(event["id"]),
                        away=away,
                        home=home,
                        start=datetime.fromtimestamp(
                            int(event["startTime"]) / 1000, UTC
                        ),
                        away_ml=prices.get(away),
                        home_ml=prices.get(home),
                    )
                )
            except (KeyError, TypeError, ValueError):
                log.warning("Skipping malformed Bovada event %s", event.get("id"))
    return sorted(games, key=lambda game: (game.start, game.away))


class BovadaClient:
    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout

    async def games(self) -> list[Game]:
        async with httpx.AsyncClient(timeout=self.timeout, headers=HEADERS) as client:
            response = await client.get(FEED_URL, params=FEED_PARAMS)
            response.raise_for_status()
            return parse_games(response.json())

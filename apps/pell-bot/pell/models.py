from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class Game:
    """One NHL game with Bovada's full-game moneyline (None when the
    market is missing, for example pulled on goalie or injury news)."""

    id: str
    away: str
    home: str
    start: datetime
    away_ml: int | None
    home_ml: int | None

    @property
    def has_line(self) -> bool:
        return self.away_ml is not None and self.home_ml is not None

    def price(self, side: str) -> int | None:
        return self.away_ml if side == "a" else self.home_ml

    def team(self, side: str) -> str:
        return self.away if side == "a" else self.home


def utc_now() -> datetime:
    return datetime.now(UTC)


def timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def nickname(team: str) -> str:
    """'Columbus Blue Jackets' -> 'Blue Jackets', 'Utah Mammoth' -> 'Mammoth'."""
    for prefix in ("Blue ", "Red ", "Maple ", "Golden "):
        index = team.find(prefix)
        if index > 0:
            return team[index:]
    return team.split()[-1]


def team_key(team: str) -> str:
    """Accent-, case- and punctuation-free name for matching Bovada to ESPN
    ('Montréal' vs 'Montreal', 'St. Louis' vs 'St Louis')."""
    folded = unicodedata.normalize("NFKD", team)
    return "".join(ch for ch in folded.casefold() if ch.isalnum())


def format_price(price: int | None) -> str:
    if price is None:
        return "—"
    return f"+{price}" if price > 0 else str(price)


def profit(price: int, won: bool) -> float:
    """Units won or lost on a 1-unit stake at an American price."""
    if not won:
        return -1.0
    return price / 100 if price > 0 else 100 / -price

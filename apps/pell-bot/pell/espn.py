"""NHL final scores from ESPN's scoreboard.

ESPN's edge has refused ``site.api.espn.com`` to this server (HTTP 403) while
the ``site.web.api.espn.com`` mirror serves the same JSON, so the mirror is
tried first.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx

from .models import team_key


HOSTS = ("site.web.api.espn.com", "site.api.espn.com")
PATH = "/apis/site/v2/sports/hockey/nhl/scoreboard"
VOID_STATUSES = {"STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_SUSPENDED"}


@dataclass(frozen=True)
class Result:
    away: str
    home: str
    away_score: int | None
    home_score: int | None
    # "final", or "void" for a postponed or canceled game.
    status: str


def parse_results(payload: Any) -> list[Result]:
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise ValueError("ESPN response is missing an events list")
    results = []
    for event in payload["events"]:
        try:
            status = event["status"]["type"]
            competitors = event["competitions"][0]["competitors"]
            teams = {c["homeAway"]: c for c in competitors}
            away, home = teams["away"], teams["home"]
            if status.get("name") in VOID_STATUSES:
                state = "void"
            elif status.get("completed"):
                state = "final"
            else:
                continue
            results.append(
                Result(
                    away=str(away["team"]["displayName"]),
                    home=str(home["team"]["displayName"]),
                    away_score=int(away["score"]) if state == "final" else None,
                    home_score=int(home["score"]) if state == "final" else None,
                    status=state,
                )
            )
        except (IndexError, KeyError, TypeError, ValueError):
            continue
    return results


def find_result(results: list[Result], away: str, home: str) -> Result | None:
    for result in results:
        if team_key(result.away) == team_key(away) and team_key(result.home) == team_key(home):
            return result
    return None


class EspnClient:
    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout

    async def results(self, day: date) -> list[Result]:
        error: Exception | None = None
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for host in HOSTS:
                try:
                    response = await client.get(
                        f"https://{host}{PATH}", params={"dates": f"{day:%Y%m%d}"}
                    )
                    response.raise_for_status()
                    return parse_results(response.json())
                except (httpx.HTTPError, ValueError) as exc:
                    error = exc
        assert error is not None
        raise error

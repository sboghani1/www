"""Verify quotes before constructing any decision buttons."""
from __future__ import annotations

import gzip
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .espn import Half, break_window, halftime, stamp

PERIODS = {"game": "Full game", "2h": "2nd half only"}
SIDES = {"spread": ("away", "home"), "total": ("over", "under")}


@dataclass(frozen=True)
class Choice:
    period: str
    market: str
    side: str
    line: float
    price: int
    include_ot: bool

    def label(self, half: Half):
        if self.market == "spread":
            return f"{half.abbr[int(self.side == 'home')]} {self.line:+g} ({self.price:+})"
        return f"{self.side.title()} {self.line:g} ({self.price:+})"

    def grade(self, final):
        a, h = final[0 if self.include_ot else 1]
        if self.period == "2h":
            a, h = a - final[2][0], h - final[2][1]
        if self.market == "spread":
            margin = (a - h if self.side == "away" else h - a) + self.line
        else:
            margin = (a + h - self.line) * (1 if self.side == "over" else -1)
        return ("Win" if margin > 0 else "Loss" if margin < 0 else "Push"), (a, h)


@dataclass(frozen=True)
class Capture:
    book: str
    at: str
    evidence: str
    choices: tuple[Choice, ...]


def pair(period, market, include_ot, outcomes):
    if period not in PERIODS or market not in SIDES or type(include_ot) is not bool:
        raise ValueError("unknown market, period or OT rule")
    if set(outcomes) != set(SIDES[market]):
        raise ValueError("a market needs exactly two opposite sides")
    result = []
    for side in SIDES[market]:
        value = outcomes[side]
        line = float(value["line"])
        price = str(value["price"]).upper()
        price = 100 if price == "EVEN" else int(price)
        if not math.isfinite(line) or not (line * 2).is_integer() or abs(price) < 100:
            raise ValueError("invalid line or American price")
        result.append(Choice(period, market, side, line, price, include_ot))
    a, b = result
    if (market == "spread" and a.line != -b.line) or (market == "total" and not a.line == b.line > 0):
        raise ValueError("mismatched market handicaps")
    return result


def verify_time(summary, half, captured, now):
    start, end = break_window(summary, half.sport)
    if start is None or captured < start or captured > now:
        raise ValueError("quote not verifiably after Q2 and at/before now")
    if end is None:
        if (not halftime(summary["header"]["competitions"][0]["status"])
                or now - captured > timedelta(minutes=5) or captured - start > timedelta(hours=1)):
            raise ValueError("no verifiable Q3 boundary for archived quote")
    elif captured >= end:
        raise ValueError("quote at/after Q3")


def manual(data, summary, half, now):
    if (data["event"] != half.event or data["sport"] != half.sport or
            list(half.abbr) != data["away_home"] or data["checkpoint"] != "halftime"):
        raise ValueError("manual quote identity or checkpoint mismatch")
    at = stamp(data["captured_at"])
    verify_time(summary, half, at, now)
    book, evidence = data["book"].strip(), data["evidence"].strip()
    if not book or len(book) > 40 or not evidence:
        raise ValueError("name the book and identify the original observation")
    choices = []
    seen = set()
    for m in data["markets"]:
        key = (m["period"], m["market"])
        if m["status"] != "open" or key in seen:
            raise ValueError("manual market must be open and unique")
        seen.add(key)
        choices.extend(pair(*key, m["include_ot"], m["outcomes"]))
    if not choices:
        raise ValueError("no observed markets")
    return Capture(book, at.isoformat(), f"Manual: {evidence}", tuple(choices))


def team_key(name):
    return re.sub(r"[^a-z0-9 ]", "", name.lower()).split()


def matches(event, half):
    if (event.get("live") is not True or event.get("type") != "GAMEEVENT"
            or event.get("status") not in {"O", "U"}):
        return False
    teams = {c["home"]: c for c in event.get("competitors", [])}
    if set(teams) != {False, True}:
        return False
    for home, name in enumerate(half.names):
        t = teams[bool(home)]
        full, book, nick = team_key(name), team_key(t["name"]), team_key(t.get("shortName", ""))
        if full != book and not (nick and full[-len(nick):] == nick and book[-len(nick):] == nick):
            return False
    tip = datetime.fromtimestamp(int(event["startTime"]) / 1000, UTC)
    return abs(stamp(half.start) - tip) <= timedelta(hours=1)


def bovada(event, half, at):
    if not matches(event, half):
        raise ValueError("Bovada event not a matching live game")
    choices = {}
    for group in event.get("displayGroups", []):
        if group.get("alternateType") is True:
            continue
        for m in group["markets"]:
            desc = m["description"].casefold()
            period = {"G": "game", "2H": "2h", "H2": "2h"}.get(m["period"].get("abbreviation"))
            market = {"point spread": "spread", "total": "total"}.get(desc)
            if not period or not market or m.get("status") != "O":
                continue
            outs = m["outcomes"]
            if len(outs) != 2 or not all(o.get("status") == "O" for o in outs):
                continue
            types = {"A": "away", "H": "home", "O": "over", "U": "under"}
            packed = {types[o["type"]]: {"line": o["price"]["handicap"], "price": o["price"]["american"]}
                      for o in outs if o.get("type") in types}
            new = pair(period, market, True, packed)
            key = (period, market)
            if key in choices and choices[key] != new:
                raise ValueError("ambiguous duplicate Bovada market")
            choices[key] = new
    if not choices:
        raise ValueError("no complete open spreads or totals")
    return Capture("Bovada", at.isoformat(), f"Bovada event {event['id']}",
                   tuple(c for key in sorted(choices, key=lambda k: (k[0] != "game", k[1]))
                         for c in choices[key]))


def archive_rows(path: Path):
    """On-time rows per game, newest first; only the newest is eligible for live."""
    rows = {}
    if not path.exists():
        return rows
    for raw in path.read_bytes().splitlines(keepends=True):
        if not raw.endswith(b"\n"):  # A live collector may still be appending this row.
            continue
        row = json.loads(raw)
        if row["checkpoint"] != "half":
            continue
        g = row["espn"]
        if (row["late"] is not False or g["state"] != "in" or g["period"] != 2 or
                not (g["status_name"] in {"STATUS_HALFTIME", "STATUS_END_PERIOD"}
                     or str(g.get("detail")).lower() == "halftime")):
            continue
        rows.setdefault(g["espn_id"], []).append(row)
    return {event: sorted(group, key=lambda r: r["captured_utc"], reverse=True)
            for event, group in rows.items()}


def archived(path, row, summary, half, now):
    g = row["espn"]
    if (row["bovada_live"] is not True or not row["bovada_event_id"]
            or row["same_line_as_previous_checkpoint"]
            or tuple(g[s]["score"] for s in ("away", "home")) != half.scores):
        raise ValueError("archive has no trustworthy matching live observation")
    clock = row["captured_utc"]
    at = datetime.strptime(clock, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    verify_time(summary, half, at, now)
    with gzip.open(path.parent / "raw" / f"bovada_{at:%Y%m%dT%H%M%SZ}.json.gz", "rt") as source:
        for document in source:  # fallback poll is a second JSON document
            for block in json.loads(document):
                if block["path"][0]["link"] != "/basketball/nba":
                    continue
                for event in block["events"]:
                    if event["id"] == row["bovada_event_id"] and matches(event, half):
                        # Bovada sets an event's lastModified shortly before tip-off and does
                        # not move it with in-game prices, so it cannot date a halftime quote.
                        # The collector stamps the poll just before its request.
                        modified = datetime.fromtimestamp(int(event["lastModified"]) / 1000, UTC)
                        if (modified - at).total_seconds() > 15:
                            raise ValueError("archive contains a misdated book response")
                        return bovada(event, half, at)
    raise ValueError("no matching live event in original archive response")

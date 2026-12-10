"""Spread-change guesses on games the user looked at but didn't bait.

After a game's line is revealed (a 🆕 message or /bait) and not baited, Bell
keeps checking it. When the spread moves from the last number the user saw,
Bell asks which way it moved before showing the new number, and records
whether the guess was right with both numbers. A newer move replaces an
unanswered question. Thirty minutes before tip, games with at least one
answered guess get a last chance to take the bait at the current number.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .bait import describe_bait, side_quote
from .models import MarketEvent, parse_timestamp, timestamp
from .store import DecisionStore


LAST_CHANCE = timedelta(minutes=30)
# Only a full-point move is asked about (half points are noise); answers to
# smaller moves asked before 2026-11-29 stay stored but are not counted.
GUESS_MOVE = 1.0
MISCLICK_WINDOW = timedelta(minutes=30)  # an answer can be switched once in this time
# Before the last chance: every 3 hours until 4 hours out, then hourly.
GUESS_OFFSETS = (LAST_CHANCE, *(timedelta(hours=h) for h in range(1, 5)))
EARLY_EVERY = timedelta(hours=3)


def next_guess_check(commence_time: str, now: datetime) -> datetime | None:
    commence = parse_timestamp(commence_time)
    offsets = list(GUESS_OFFSETS)
    early = GUESS_OFFSETS[-1] + EARLY_EVERY
    while commence - early > now:
        offsets.append(early)
        early += EARLY_EVERY
    due = [commence - offset for offset in offsets if commence - offset > now]
    return min(due, default=None)


def reference_side(event: MarketEvent) -> tuple[str, float] | None:
    """The team whose spread is tracked: the favorite (the home team at a
    pick'em), with its spread; None without a spread."""
    sides = []
    for team in (event.home_team, event.away_team):
        pick_type, line, _ = side_quote(event, team)
        if pick_type == "spread" and line is not None:
            sides.append((line, team))
    if not sides:
        return None
    line, team = min(sides)
    return team, line


def spread_for(event: MarketEvent, team: str) -> float | None:
    pick_type, line, _ = side_quote(event, team)
    return line if pick_type == "spread" else None


def _short(team: str) -> str:
    return team.split()[-1]


def _line(line: float) -> str:
    return "pk" if line == 0 else f"{line:+g}"


def _number(team: str, line: float) -> str:
    return f"{_short(team)} {_line(line)}"


class GuessStore:
    def __init__(self, store: DecisionStore) -> None:
        self.store = store

    def initialize(self) -> None:
        with self.store.connect() as connection:
            connection.executescript(
                """
                -- Revealed, unbaited games being watched for line moves: the
                -- last number the user saw, for the tracked team.
                CREATE TABLE IF NOT EXISTS line_watch (
                    event_id TEXT PRIMARY KEY,
                    commence_time TEXT NOT NULL,
                    away_team TEXT NOT NULL,
                    home_team TEXT NOT NULL,
                    team TEXT NOT NULL,
                    seen_line REAL NOT NULL,
                    seen_at TEXT NOT NULL,
                    next_check_at TEXT,
                    last_chance_at TEXT
                );

                CREATE TABLE IF NOT EXISTS spread_guesses (
                    id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    commence_time TEXT NOT NULL,
                    away_team TEXT NOT NULL,
                    home_team TEXT NOT NULL,
                    team TEXT NOT NULL,
                    prev_line REAL NOT NULL,
                    new_line REAL NOT NULL,
                    prompted_at TEXT NOT NULL,
                    telegram_message_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN (
                        'open','answered','superseded'
                    )),
                    -- 'toward': the tracked team's spread got bigger
                    -- (more favored); 'away': it moved to the other side.
                    guess TEXT CHECK(guess IN ('toward','away')),
                    correct INTEGER,
                    answered_at TEXT
                );
                CREATE INDEX IF NOT EXISTS spread_guesses_game
                    ON spread_guesses(event_id, status);
                """
            )
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(spread_guesses)")
            }
            if "source" not in columns:
                # 'watch': a revealed game you didn't bait; 'bait': a line
                # alert on a game you baited.
                connection.execute(
                    "ALTER TABLE spread_guesses ADD COLUMN source TEXT NOT NULL "
                    "DEFAULT 'watch'"
                )
            if "misclick" not in columns:
                # 1: the answer was switched as a misclick after the result
                # was shown (kept visible in stats).
                connection.execute(
                    "ALTER TABLE spread_guesses ADD COLUMN misclick INTEGER "
                    "NOT NULL DEFAULT 0"
                )
            connection.commit()

    def watch(
        self, event: MarketEvent, team: str, line: float, seen_at: datetime, now: datetime
    ) -> None:
        """Start watching from the number seen (kept if already watched)."""
        with self.store.connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO line_watch (event_id, commence_time,
                    away_team, home_team, team, seen_line, seen_at, next_check_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.id,
                    event.commence_time,
                    event.away_team,
                    event.home_team,
                    team,
                    line,
                    timestamp(seen_at),
                    _stamp(next_guess_check(event.commence_time, now)),
                ),
            )
            connection.commit()

    def watched(self) -> set[str]:
        with self.store.connect() as connection:
            return {
                row["event_id"]
                for row in connection.execute("SELECT event_id FROM line_watch")
            }

    def due(self, now: datetime) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM line_watch WHERE next_check_at IS NOT NULL "
                "AND next_check_at<=?",
                (timestamp(now),),
            ).fetchall()
        return [dict(row) for row in rows]

    def reschedule(self, event_id: str, now: datetime) -> None:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT commence_time FROM line_watch WHERE event_id=?", (event_id,)
            ).fetchone()
            if row is not None:
                connection.execute(
                    "UPDATE line_watch SET next_check_at=? WHERE event_id=?",
                    (_stamp(next_guess_check(row["commence_time"], now)), event_id),
                )
            connection.commit()

    def stop(self, event_id: str) -> None:
        with self.store.connect() as connection:
            connection.execute("DELETE FROM line_watch WHERE event_id=?", (event_id,))
            connection.commit()

    def saw(self, event_id: str, line: float, now: datetime) -> None:
        with self.store.connect() as connection:
            connection.execute(
                "UPDATE line_watch SET seen_line=?, seen_at=? WHERE event_id=?",
                (line, timestamp(now), event_id),
            )
            connection.commit()

    def open_question(self, event_id: str) -> dict[str, Any] | None:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT * FROM spread_guesses WHERE event_id=? AND status='open' "
                "ORDER BY prompted_at DESC LIMIT 1",
                (event_id,),
            ).fetchone()
        return dict(row) if row else None

    def open_guess(
        self, watch: dict[str, Any], new_line: float, now: datetime, source: str = "watch"
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """A new question; returns it and the open ones it replaces."""
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replaced = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM spread_guesses WHERE event_id=? AND status='open'",
                    (watch["event_id"],),
                ).fetchall()
            ]
            connection.execute(
                "UPDATE spread_guesses SET status='superseded' "
                "WHERE event_id=? AND status='open'",
                (watch["event_id"],),
            )
            guess_id = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO spread_guesses (id, event_id, commence_time, away_team,
                    home_team, team, prev_line, new_line, prompted_at, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    guess_id,
                    watch["event_id"],
                    watch["commence_time"],
                    watch["away_team"],
                    watch["home_team"],
                    watch["team"],
                    watch["seen_line"],
                    new_line,
                    timestamp(now),
                    source,
                ),
            )
            row = connection.execute(
                "SELECT * FROM spread_guesses WHERE id=?", (guess_id,)
            ).fetchone()
            connection.commit()
        return dict(row), replaced

    def link_message(self, guess_id: str, message_id: int) -> None:
        with self.store.connect() as connection:
            connection.execute(
                "UPDATE spread_guesses SET telegram_message_id=? WHERE id=?",
                (message_id, guess_id),
            )
            connection.commit()

    def get(self, guess_id: str) -> dict[str, Any] | None:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT * FROM spread_guesses WHERE id=?", (guess_id,)
            ).fetchone()
        return dict(row) if row else None

    def answer(self, guess_id: str, guess: str, now: datetime) -> dict[str, Any] | None:
        """Grade an open question; None if it was answered or replaced."""
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM spread_guesses WHERE id=? AND status='open'",
                (guess_id,),
            ).fetchone()
            if row is None:
                connection.commit()
                return None
            correct = guess == moved_toward(row["prev_line"], row["new_line"])
            connection.execute(
                "UPDATE spread_guesses SET status='answered', guess=?, correct=?, "
                "answered_at=? WHERE id=?",
                (guess, int(correct), timestamp(now), guess_id),
            )
            updated = connection.execute(
                "SELECT * FROM spread_guesses WHERE id=?", (guess_id,)
            ).fetchone()
            connection.commit()
        return dict(updated)

    def switch(self, guess_id: str, now: datetime) -> dict[str, Any] | None:
        """A misclick: the answer becomes the other direction, once, within
        ``MISCLICK_WINDOW`` of answering; None if not allowed."""
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM spread_guesses WHERE id=? AND status='answered' "
                "AND misclick=0",
                (guess_id,),
            ).fetchone()
            if row is None or now - parse_timestamp(row["answered_at"]) > MISCLICK_WINDOW:
                connection.commit()
                return None
            guess = "away" if row["guess"] == "toward" else "toward"
            connection.execute(
                "UPDATE spread_guesses SET guess=?, correct=?, misclick=1 WHERE id=?",
                (
                    guess,
                    int(guess == moved_toward(row["prev_line"], row["new_line"])),
                    guess_id,
                ),
            )
            updated = connection.execute(
                "SELECT * FROM spread_guesses WHERE id=?", (guess_id,)
            ).fetchone()
            connection.commit()
        return dict(updated)

    def answered(self, event_id: str) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM spread_guesses WHERE event_id=? AND status='answered' "
                "AND abs(new_line - prev_line) >= ? ORDER BY prompted_at",
                (event_id, GUESS_MOVE),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_last_chance(self, event_id: str, now: datetime) -> None:
        with self.store.connect() as connection:
            connection.execute(
                "UPDATE line_watch SET last_chance_at=?, next_check_at=NULL "
                "WHERE event_id=?",
                (timestamp(now), event_id),
            )
            connection.commit()

    def all(self) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM spread_guesses WHERE status='answered' "
                "AND abs(new_line - prev_line) >= ? ORDER BY prompted_at",
                (GUESS_MOVE,),
            ).fetchall()
        return [dict(row) for row in rows]


def _stamp(value: datetime | None) -> str | None:
    return timestamp(value) if value is not None else None


def moved_toward(prev_line: float, new_line: float) -> str:
    """'toward' when the tracked team's spread went down (more favored)."""
    return "toward" if new_line < prev_line else "away"


def other_team(row: dict[str, Any]) -> str:
    return row["away_team"] if row["team"] == row["home_team"] else row["home_team"]


def format_question(row: dict[str, Any], eastern) -> str:
    start = parse_timestamp(row["commence_time"]).astimezone(eastern)
    return (
        f"🔮 Line moved: {row['away_team']} @ {row['home_team']} "
        f"({start:%a %-I:%M %p} ET)\n"
        f"You last saw {_number(row['team'], row['prev_line'])}. "
        "Which way did it move?"
    )


def question_keyboard(row: dict[str, Any]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"🔼 Toward {_short(row['team'])}",
                    callback_data=f"guess:{row['id']}:t",
                ),
                InlineKeyboardButton(
                    f"🔽 Toward {_short(other_team(row))}",
                    callback_data=f"guess:{row['id']}:a",
                ),
            ]
        ]
    )


def format_answer(row: dict[str, Any], now_line: float | None) -> str:
    toward = row["team"] if row["guess"] == "toward" else other_team(row)
    moved = row["team"] if moved_toward(row["prev_line"], row["new_line"]) == "toward" else other_team(row)
    text = (
        f"🔮 {row['away_team']} @ {row['home_team']}: you guessed toward "
        f"{_short(toward)}, {'✅ right' if row['correct'] else '❌ wrong'}. "
        f"{_number(row['team'], row['prev_line'])} → {_line(row['new_line'])} "
        f"(toward {_short(moved)})."
    )
    if row.get("misclick"):
        text += " (switched: misclick)"
    if now_line is not None and now_line != row["new_line"]:
        text += f" Now {_number(row['team'], now_line)}."
    return text


def misclick_button(row: dict[str, Any], now: datetime) -> InlineKeyboardButton | None:
    if row.get("misclick") or now - parse_timestamp(row["answered_at"]) > MISCLICK_WINDOW:
        return None
    other = other_team(row) if row["guess"] == "toward" else row["team"]
    return InlineKeyboardButton(
        f"↩️ Misclick: I meant toward {_short(other)}",
        callback_data=f"guessfix:{row['id']}",
    )


def format_last_chance(
    watch: dict[str, Any], answered: list[dict[str, Any]], event: MarketEvent, eastern
) -> str:
    start = parse_timestamp(event.commence_time).astimezone(eastern)
    right = sum(row["correct"] for row in answered)
    now_line = spread_for(event, watch["team"])
    first = answered[0]["prev_line"]
    now = _number(watch["team"], now_line) if now_line is not None else "no spread"
    return (
        f"⏳ Last chance: {event.away_team} @ {event.home_team} tips at "
        f"{start:%-I:%M %p} ET.\n"
        f"You first saw {_number(watch['team'], first)}; now {now}. "
        f"Your change guesses here: {right} of {len(answered)} right.\n"
        "Take the bait?"
    )


def format_bait_question(
    row: dict[str, Any], last: dict[str, Any], label: str, eastern
) -> str:
    """A line alert on a baited game, asked as a guess: the number you
    last saw, not the new one."""
    verb = "took" if last["action"] == "take" else "passed on"
    when = parse_timestamp(last["created_at"]).astimezone(eastern)
    text = (
        f"⏰ {label}: your bait's line moved.\n"
        f"🔄 {row['away_team']} @ {row['home_team']}\n"
        f"You {verb} {describe_bait(last)} at {when:%-I:%M %p} ET."
    )
    if row["prev_line"] != (last["line"] or 0):
        text += f" Last you saw: {_number(row['team'], row['prev_line'])}."
    return text + " Which way did it move?"


def format_guess_stats(rows: list[dict[str, Any]]) -> list[str]:
    if not rows:
        return []
    results: Counter = Counter()
    by_kind: dict[str, Counter] = {}
    for row in rows:
        results[row["correct"]] += 1
        kind = (
            "line grew toward the favorite"
            if moved_toward(row["prev_line"], row["new_line"]) == "toward"
            else "line moved toward the underdog"
        )
        by_kind.setdefault(kind, Counter())[row["correct"]] += 1
    total = results[1] + results[0]
    switched = sum(row.get("misclick", 0) for row in rows)
    lines = [
        "",
        "🔮 Spread change guesses",
        f"• all: {results[1]}-{results[0]} ({results[1] / total:.0%} right)"
        + (f", {switched} switched as misclicks" if switched else ""),
    ]
    for kind, counts in sorted(by_kind.items()):
        lines.append(f"• when the {kind}: {counts[1]}-{counts[0]}")
    for source, label in (("bait", "on games you baited"), ("watch", "on games you didn't bait")):
        counts = Counter(row["correct"] for row in rows if row.get("source", "watch") == source)
        if counts:
            lines.append(f"• {label}: {counts[1]}-{counts[0]}")
    return lines

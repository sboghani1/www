"""SQLite state: games seen on Bovada, which lines were revealed, and picks."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from .models import Game, parse_timestamp, timestamp


SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    event_id TEXT PRIMARY KEY,
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    start TEXT NOT NULL,
    away_ml INTEGER,
    home_ml INTEGER,
    seen_at TEXT NOT NULL
);
-- A game's line stays hidden until 👀 is tapped; the prices shown then are
-- kept so a later study can tell what the reveal looked like.
CREATE TABLE IF NOT EXISTS reveals (
    event_id TEXT PRIMARY KEY,
    revealed_at TEXT NOT NULL,
    away_ml INTEGER,
    home_ml INTEGER
);
-- One moneyline bait per game. ``price`` is the number on the button you
-- tapped; ``book_price`` is Bovada's at the moment of the tap.
CREATE TABLE IF NOT EXISTS picks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    side TEXT NOT NULL CHECK (side IN ('a', 'h')),
    team TEXT NOT NULL,
    price INTEGER NOT NULL,
    book_price INTEGER,
    picked_at TEXT NOT NULL,
    revealed_at TEXT,
    away TEXT NOT NULL,
    home TEXT NOT NULL,
    start TEXT NOT NULL,
    result TEXT CHECK (result IN ('win', 'loss', 'void')),
    away_score INTEGER,
    home_score INTEGER,
    graded_at TEXT
);
"""


def _game(row: sqlite3.Row) -> Game:
    return Game(
        id=row["event_id"],
        away=row["away"],
        home=row["home"],
        start=parse_timestamp(row["start"]),
        away_ml=row["away_ml"],
        home_ml=row["home_ml"],
    )


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    # --- games ------------------------------------------------------------

    def save_games(self, games: Iterable[Game], now: datetime) -> None:
        with self.connect() as db:
            db.executemany(
                """
                INSERT INTO games (event_id, away, home, start, away_ml, home_ml, seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    away=excluded.away, home=excluded.home, start=excluded.start,
                    away_ml=excluded.away_ml, home_ml=excluded.home_ml,
                    seen_at=excluded.seen_at
                """,
                [
                    (g.id, g.away, g.home, timestamp(g.start), g.away_ml, g.home_ml, timestamp(now))
                    for g in games
                ],
            )

    def game(self, event_id: str) -> Game | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM games WHERE event_id=?", (event_id,)
            ).fetchone()
        return _game(row) if row else None

    def games_between(self, start: datetime, end: datetime) -> list[Game]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM games WHERE start>=? AND start<? ORDER BY start, away",
                (timestamp(start), timestamp(end)),
            ).fetchall()
        return [_game(row) for row in rows]

    # --- reveals ----------------------------------------------------------

    def reveal(self, game: Game, now: datetime) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO reveals (event_id, revealed_at, away_ml, home_ml) "
                "VALUES (?, ?, ?, ?)",
                (game.id, timestamp(now), game.away_ml, game.home_ml),
            )

    def revealed_ids(self) -> set[str]:
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT event_id FROM reveals")}

    # --- picks ------------------------------------------------------------

    def record_pick(
        self,
        game: Game,
        side: str,
        price: int,
        book_price: int | None,
        now: datetime,
    ) -> dict[str, Any] | None:
        """The new pick, or None when the game already has one."""
        with self.connect() as db:
            revealed = db.execute(
                "SELECT revealed_at FROM reveals WHERE event_id=?", (game.id,)
            ).fetchone()
            cursor = db.execute(
                """
                INSERT OR IGNORE INTO picks
                    (event_id, side, team, price, book_price, picked_at,
                     revealed_at, away, home, start)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    game.id, side, game.team(side), price, book_price,
                    timestamp(now), revealed[0] if revealed else None,
                    game.away, game.home, timestamp(game.start),
                ),
            )
            if cursor.rowcount == 0:
                return None
            row = db.execute(
                "SELECT * FROM picks WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
        return dict(row)

    def pick(self, pick_id: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM picks WHERE id=?", (pick_id,)).fetchone()
        return dict(row) if row else None

    def picks_for(self, event_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = list(event_ids)
        if not ids:
            return {}
        with self.connect() as db:
            rows = db.execute(
                f"SELECT * FROM picks WHERE event_id IN ({','.join('?' * len(ids))})",
                ids,
            ).fetchall()
        return {row["event_id"]: dict(row) for row in rows}

    def delete_pick(self, pick_id: int, now: datetime) -> dict[str, Any] | None:
        """Undo a mis-tap: only before puck drop and before grading."""
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM picks WHERE id=? AND result IS NULL AND start>?",
                (pick_id, timestamp(now)),
            ).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM picks WHERE id=?", (pick_id,))
        return dict(row)

    def ungraded(self, started_before: datetime) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM picks WHERE result IS NULL AND start<? ORDER BY start",
                (timestamp(started_before),),
            ).fetchall()
        return [dict(row) for row in rows]

    def grade(
        self,
        pick_id: int,
        result: str,
        away_score: int | None,
        home_score: int | None,
        now: datetime,
    ) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE picks SET result=?, away_score=?, home_score=?, graded_at=? "
                "WHERE id=?",
                (result, away_score, home_score, timestamp(now), pick_id),
            )

    def all_picks(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM picks ORDER BY start, id").fetchall()
        return [dict(row) for row in rows]

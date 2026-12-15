"""SQLite state: games seen on Bovada, members and invites, and each
member's reveals and picks."""

from __future__ import annotations

import secrets
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .models import Game, parse_timestamp, timestamp


INVITE_TTL = timedelta(days=7)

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
-- Pell is invite-only. The owner (TELEGRAM_ALLOWED_USER_ID) is always a
-- member; removed members keep their rows with active=0.
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    username TEXT,
    invited_by INTEGER,
    joined_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
-- Games announced as 🆕: first seen with a moneyline inside the board's
-- window. ``ready_at`` is when the batch closed; ``seeded`` games were already
-- posted when alerts started and are never announced.
CREATE TABLE IF NOT EXISTS new_games (
    event_id TEXT PRIMARY KEY,
    first_seen_at TEXT NOT NULL,
    ready_at TEXT,
    seeded INTEGER NOT NULL DEFAULT 0
);
-- Which member was sent which 🆕 game, and in which message (NULL when
-- Telegram refused it, for example a member who blocked the bot).
CREATE TABLE IF NOT EXISTS alerts (
    user_id INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    message_id INTEGER,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (user_id, event_id)
);
-- Single-use invite codes, valid for INVITE_TTL.
CREATE TABLE IF NOT EXISTS invites (
    code TEXT PRIMARY KEY,
    created_by INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    used_by INTEGER,
    used_at TEXT
);
-- A game's line stays hidden from a member until they tap 👀; the prices
-- shown then are kept so a later study can tell what the reveal looked like.
CREATE TABLE IF NOT EXISTS reveals (
    user_id INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    revealed_at TEXT NOT NULL,
    away_ml INTEGER,
    home_ml INTEGER,
    PRIMARY KEY (user_id, event_id)
);
-- One moneyline bait per member per game. ``price`` is the number on the
-- button tapped; ``book_price`` is Bovada's at the moment of the tap.
CREATE TABLE IF NOT EXISTS picks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    event_id TEXT NOT NULL,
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
    graded_at TEXT,
    UNIQUE (user_id, event_id)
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


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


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

    def initialize(self, owner_id: int, now: datetime) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            self._migrate_single_user(db, owner_id)
            db.executescript(SCHEMA)
            db.execute(
                "INSERT OR IGNORE INTO users (user_id, name, joined_at) VALUES (?, ?, ?)",
                (owner_id, "Owner", timestamp(now)),
            )
            db.execute("UPDATE users SET active=1 WHERE user_id=?", (owner_id,))

    @staticmethod
    def _migrate_single_user(db: sqlite3.Connection, owner_id: int) -> None:
        """Before members (2026-12-15) reveals and picks had no user_id;
        they all belong to the owner."""
        for table in ("reveals", "picks"):
            columns = _columns(db, table)
            if columns and "user_id" not in columns:
                db.execute(f"ALTER TABLE {table} RENAME TO {table}_single")
        if not (_columns(db, "reveals_single") or _columns(db, "picks_single")):
            return
        db.executescript(SCHEMA)
        if _columns(db, "reveals_single"):
            db.execute(
                "INSERT INTO reveals (user_id, event_id, revealed_at, away_ml, home_ml) "
                "SELECT ?, event_id, revealed_at, away_ml, home_ml FROM reveals_single",
                (owner_id,),
            )
            db.execute("DROP TABLE reveals_single")
        if _columns(db, "picks_single"):
            db.execute(
                "INSERT INTO picks (id, user_id, event_id, side, team, price, book_price, "
                "picked_at, revealed_at, away, home, start, result, away_score, "
                "home_score, graded_at) "
                "SELECT id, ?, event_id, side, team, price, book_price, picked_at, "
                "revealed_at, away, home, start, result, away_score, home_score, "
                "graded_at FROM picks_single",
                (owner_id,),
            )
            db.execute("DROP TABLE picks_single")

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

    # --- members and invites ----------------------------------------------

    def member(self, user_id: int) -> dict[str, Any] | None:
        """An active member, or None."""
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM users WHERE user_id=? AND active=1", (user_id,)
            ).fetchone()
        return dict(row) if row else None

    def members(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT users.*, COUNT(picks.id) AS picks FROM users "
                "LEFT JOIN picks ON picks.user_id=users.user_id "
                "WHERE users.active=1 GROUP BY users.user_id ORDER BY users.joined_at"
            ).fetchall()
        return [dict(row) for row in rows]

    def update_name(self, user_id: int, name: str, username: str | None) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE users SET name=?, username=? WHERE user_id=? "
                "AND (name IS NOT ? OR username IS NOT ?)",
                (name, username, user_id, name, username),
            )

    def remove_member(self, user_id: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM users WHERE user_id=? AND active=1", (user_id,)
            ).fetchone()
            if row is None:
                return None
            db.execute("UPDATE users SET active=0 WHERE user_id=?", (user_id,))
        return dict(row)

    def create_invite(self, created_by: int, now: datetime) -> str:
        code = secrets.token_urlsafe(12)
        with self.connect() as db:
            db.execute(
                "INSERT INTO invites (code, created_by, created_at) VALUES (?, ?, ?)",
                (code, created_by, timestamp(now)),
            )
        return code

    def redeem_invite(
        self, code: str, user_id: int, name: str, username: str | None, now: datetime
    ) -> int | None:
        """Make the user a member with an unused, unexpired code; returns
        who invited them, or None when the code is not valid."""
        with self.connect() as db:
            invite = db.execute(
                "SELECT * FROM invites WHERE code=? AND used_by IS NULL AND created_at>?",
                (code, timestamp(now - INVITE_TTL)),
            ).fetchone()
            if invite is None:
                return None
            db.execute(
                "UPDATE invites SET used_by=?, used_at=? WHERE code=?",
                (user_id, timestamp(now), code),
            )
            db.execute(
                """
                INSERT INTO users (user_id, name, username, invited_by, joined_at, active)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(user_id) DO UPDATE SET
                    name=excluded.name, username=excluded.username,
                    invited_by=excluded.invited_by, active=1
                """,
                (user_id, name, username, invite["created_by"], timestamp(now)),
            )
        return int(invite["created_by"])

    # --- 🆕 alerts ---------------------------------------------------------

    def note_new_games(self, games: Iterable[Game], now: datetime) -> int:
        """Record games seen with a line for the first time. The very first
        call only seeds what's already posted. Returns how many are new."""
        with self.connect() as db:
            seeding = db.execute("SELECT 1 FROM new_games LIMIT 1").fetchone() is None
            before = db.total_changes
            db.executemany(
                "INSERT OR IGNORE INTO new_games (event_id, first_seen_at, ready_at, seeded) "
                "VALUES (?, ?, ?, ?)",
                [
                    (g.id, timestamp(now), timestamp(now) if seeding else None, int(seeding))
                    for g in games
                ],
            )
            return 0 if seeding else db.total_changes - before

    def close_batch(self, now: datetime, quiet: timedelta, longest: timedelta) -> bool:
        """Close the pending batch once no new game appeared for ``quiet``,
        or ``longest`` after its first game."""
        with self.connect() as db:
            first, last = db.execute(
                "SELECT MIN(first_seen_at), MAX(first_seen_at) FROM new_games "
                "WHERE ready_at IS NULL"
            ).fetchone()
            if first is None:
                return False
            if now - parse_timestamp(last) < quiet and now - parse_timestamp(first) < longest:
                return False
            db.execute(
                "UPDATE new_games SET ready_at=? WHERE ready_at IS NULL", (timestamp(now),)
            )
        return True

    def alert_candidates(self, user_id: int) -> list[Game]:
        """Announced games this member hasn't been sent, revealed or picked,
        first seen after they joined."""
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT games.* FROM new_games
                JOIN games ON games.event_id=new_games.event_id
                JOIN users ON users.user_id=?
                WHERE new_games.ready_at IS NOT NULL AND new_games.seeded=0
                  AND new_games.first_seen_at>=users.joined_at
                  AND NOT EXISTS (SELECT 1 FROM alerts a
                                  WHERE a.user_id=users.user_id AND a.event_id=games.event_id)
                  AND NOT EXISTS (SELECT 1 FROM reveals r
                                  WHERE r.user_id=users.user_id AND r.event_id=games.event_id)
                  AND NOT EXISTS (SELECT 1 FROM picks p
                                  WHERE p.user_id=users.user_id AND p.event_id=games.event_id)
                ORDER BY games.start, games.away
                """,
                (user_id,),
            ).fetchall()
        return [_game(row) for row in rows]

    def record_alert(
        self, user_id: int, event_ids: Iterable[str], message_id: int | None, now: datetime
    ) -> None:
        with self.connect() as db:
            db.executemany(
                "INSERT OR REPLACE INTO alerts (user_id, event_id, message_id, sent_at) "
                "VALUES (?, ?, ?, ?)",
                [(user_id, event_id, message_id, timestamp(now)) for event_id in event_ids],
            )

    def alert_games(self, user_id: int, message_id: int) -> list[Game]:
        """The games in one of this member's 🆕 messages."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT games.* FROM alerts JOIN games ON games.event_id=alerts.event_id "
                "WHERE alerts.user_id=? AND alerts.message_id=? ORDER BY games.start, games.away",
                (user_id, message_id),
            ).fetchall()
        return [_game(row) for row in rows]

    # --- reveals ----------------------------------------------------------

    def reveal(self, user_id: int, game: Game, now: datetime) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO reveals "
                "(user_id, event_id, revealed_at, away_ml, home_ml) VALUES (?, ?, ?, ?, ?)",
                (user_id, game.id, timestamp(now), game.away_ml, game.home_ml),
            )

    def revealed_ids(self, user_id: int) -> set[str]:
        with self.connect() as db:
            return {
                row[0]
                for row in db.execute(
                    "SELECT event_id FROM reveals WHERE user_id=?", (user_id,)
                )
            }

    # --- picks ------------------------------------------------------------

    def record_pick(
        self,
        user_id: int,
        game: Game,
        side: str,
        price: int,
        book_price: int | None,
        now: datetime,
    ) -> dict[str, Any] | None:
        """The new pick, or None when this member already has one on the game."""
        with self.connect() as db:
            revealed = db.execute(
                "SELECT revealed_at FROM reveals WHERE user_id=? AND event_id=?",
                (user_id, game.id),
            ).fetchone()
            cursor = db.execute(
                """
                INSERT OR IGNORE INTO picks
                    (user_id, event_id, side, team, price, book_price, picked_at,
                     revealed_at, away, home, start)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, game.id, side, game.team(side), price, book_price,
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

    def picks_for(self, user_id: int, event_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """This member's picks on these games, by event id."""
        ids = list(event_ids)
        if not ids:
            return {}
        with self.connect() as db:
            rows = db.execute(
                f"SELECT * FROM picks WHERE user_id=? AND event_id IN ({','.join('?' * len(ids))})",
                [user_id, *ids],
            ).fetchall()
        return {row["event_id"]: dict(row) for row in rows}

    def others_picks(
        self, user_id: int, event_ids: Iterable[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Every other member's picks on these games (with their ``name``),
        in the order they were made."""
        ids = list(event_ids)
        if not ids:
            return {}
        with self.connect() as db:
            rows = db.execute(
                "SELECT picks.*, users.name AS name FROM picks "
                "JOIN users ON users.user_id=picks.user_id "
                f"WHERE picks.user_id!=? AND picks.event_id IN ({','.join('?' * len(ids))}) "
                "ORDER BY picks.picked_at, picks.id",
                [user_id, *ids],
            ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            grouped[row["event_id"]].append(dict(row))
        return dict(grouped)

    def delete_pick(self, user_id: int, pick_id: int, now: datetime) -> dict[str, Any] | None:
        """Undo a mis-tap: only your own, before puck drop and grading."""
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM picks WHERE id=? AND user_id=? AND result IS NULL AND start>?",
                (pick_id, user_id, timestamp(now)),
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

    def all_picks(self, user_id: int) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM picks WHERE user_id=? ORDER BY start, id", (user_id,)
            ).fetchall()
        return [dict(row) for row in rows]

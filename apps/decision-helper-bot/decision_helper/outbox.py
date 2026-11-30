"""Paced delivery of Bell's unprompted bait messages.

Scheduled checks fire for many games at the same minute (the top of the
hour). Instead of sending together, every unprompted message is queued and
sent one at a time, at least ``SEND_GAP`` apart, earliest tip-off first. A
newer message with the same key (the same game and kind) replaces an unsent
one, and a message whose game tipped before its turn is dropped.

Messages are marked sent before sending and never retried: Telegram can
deliver a message and still time out the reply.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any

from .models import parse_timestamp, timestamp
from .store import DecisionStore


SEND_GAP = timedelta(minutes=5)


class Outbox:
    def __init__(self, store: DecisionStore) -> None:
        self.store = store

    def initialize(self) -> None:
        with self.store.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS bait_outbox (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    commence_time TEXT NOT NULL,
                    dedupe_key TEXT,
                    kind TEXT NOT NULL DEFAULT '',
                    ref TEXT,
                    text TEXT NOT NULL,
                    markup_json TEXT,
                    status TEXT NOT NULL DEFAULT 'queued' CHECK(status IN (
                        'queued','sent','dropped'
                    )),
                    sent_at TEXT
                );
                CREATE INDEX IF NOT EXISTS bait_outbox_queue
                    ON bait_outbox(status, commence_time, created_at);
                """
            )
            connection.commit()

    def add(
        self,
        text: str,
        markup: dict[str, Any] | None,
        *,
        commence_time: str,
        now: datetime,
        key: str | None = None,
        kind: str = "",
        ref: str | None = None,
    ) -> str:
        item_id = uuid.uuid4().hex
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if key is not None:
                connection.execute(
                    "UPDATE bait_outbox SET status='dropped' "
                    "WHERE status='queued' AND dedupe_key=?",
                    (key,),
                )
            connection.execute(
                """
                INSERT INTO bait_outbox (id, created_at, commence_time, dedupe_key,
                    kind, ref, text, markup_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    timestamp(now),
                    commence_time,
                    key,
                    kind,
                    ref,
                    text,
                    json.dumps(markup) if markup is not None else None,
                ),
            )
            connection.commit()
        return item_id

    def take_next(self, now: datetime, gap: timedelta) -> dict[str, Any] | None:
        """The next message due (earliest tip-off, then oldest), marked sent;
        None while the last send is within ``gap``. Messages for games that
        already tipped are dropped."""
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            last = connection.execute(
                "SELECT MAX(sent_at) FROM bait_outbox WHERE status='sent'"
            ).fetchone()[0]
            if last is not None and now - parse_timestamp(last) < gap:
                connection.commit()
                return None
            connection.execute(
                "UPDATE bait_outbox SET status='dropped' "
                "WHERE status='queued' AND commence_time<=?",
                (timestamp(now),),
            )
            row = connection.execute(
                "SELECT * FROM bait_outbox WHERE status='queued' "
                "ORDER BY commence_time, created_at LIMIT 1"
            ).fetchone()
            if row is not None:
                connection.execute(
                    "UPDATE bait_outbox SET status='sent', sent_at=? WHERE id=?",
                    (timestamp(now), row["id"]),
                )
            connection.commit()
        if row is None:
            return None
        item = dict(row)
        item["markup"] = json.loads(item["markup_json"]) if item["markup_json"] else None
        return item

    def queued(self) -> list[dict[str, Any]]:
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM bait_outbox WHERE status='queued' "
                "ORDER BY commence_time, created_at"
            ).fetchall()
        return [dict(row) for row in rows]

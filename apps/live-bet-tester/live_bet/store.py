"""Local SQLite state shared by the read-only watcher and the private bot."""
import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

from .espn import Half, stamp
from .markets import Capture, Choice, PERIODS

# An old capture is still useful for replay, never as a current live offer.
LIVE_SECONDS = 120


@dataclass(frozen=True)
class Board:
    id: int
    half: Half
    capture: Capture | None


class Store:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS games (
              game TEXT PRIMARY KEY, final TEXT, live_card INTEGER, live_until REAL,
              break_start TEXT, break_end TEXT);
            CREATE TABLE IF NOT EXISTS cards (
              id INTEGER PRIMARY KEY, game TEXT NOT NULL REFERENCES games, at TEXT NOT NULL,
              half TEXT NOT NULL, capture TEXT, UNIQUE(game, at));
            CREATE TABLE IF NOT EXISTS issued (
              user INTEGER, card INTEGER REFERENCES cards, mode TEXT, PRIMARY KEY(user,card,mode));
            CREATE TABLE IF NOT EXISTS picks (
              user INTEGER, game TEXT REFERENCES games, card INTEGER REFERENCES cards,
              choice INTEGER NOT NULL, mode TEXT NOT NULL, PRIMARY KEY(user,game));
            CREATE TABLE IF NOT EXISTS practice_photos (
              id INTEGER PRIMARY KEY, bot INTEGER NOT NULL, user INTEGER NOT NULL,
              digest TEXT NOT NULL, options TEXT NOT NULL, message INTEGER,
              choice INTEGER CHECK(choice IN (1,2)), UNIQUE(bot,user,digest));
        """)

    def save(self, half, cap=None, *, final=None, window=(None, None), live=False, refresh_stats=False):
        game = f"{half.sport}:{half.event}"
        at = cap.at if cap else ""
        h = json.dumps(asdict(half))
        c = json.dumps(asdict(cap)) if cap else None
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO games(game) VALUES (?)", (game,))
            self.db.execute("""INSERT INTO cards(game,at,half,capture) VALUES (?,?,?,?)
                               ON CONFLICT(game,at) DO UPDATE SET half=excluded.half
                               WHERE excluded.capture IS NULL AND ?""", (game, at, h, c, refresh_stats))
            row = self.db.execute("SELECT id,capture FROM cards WHERE game=? AND at=?", (game, at)).fetchone()
            if row["capture"] != c:
                raise ValueError("conflicting quote for a frozen timestamp")
            if final:
                start, end = (dt.isoformat() if dt else None for dt in window)
                self.db.execute("UPDATE games SET final=?,live_card=NULL,break_start=?,break_end=? "
                                "WHERE game=?", (json.dumps(final), start, end, game))
            elif live and cap:
                self.db.execute("UPDATE games SET live_card=?,live_until=? WHERE game=? AND final IS NULL",
                                (row["id"], stamp(at).timestamp() + LIVE_SECONDS, game))
        return row["id"]

    def unlist(self, sport, event):
        with self.db:
            self.db.execute("UPDATE games SET live_card=NULL WHERE game=?", (f"{sport}:{event}",))

    def board(self, card):
        row = self.db.execute("SELECT half,capture FROM cards WHERE id=?", (card,)).fetchone()
        if not row:
            raise ValueError("unknown card")
        cap = json.loads(row["capture"]) if row["capture"] else None
        if cap:
            cap["choices"] = tuple(Choice(**c) for c in cap["choices"])
        return Board(card, Half(**json.loads(row["half"])), Capture(**cap) if cap else None)

    def available(self, user, mode, now):
        if mode not in {"live", "replay"}:
            raise ValueError("unknown mode")
        query = ("c.id=g.live_card AND g.live_until>?" if mode == "live" else
                 "g.final IS NOT NULL AND c.id=(SELECT id FROM cards x WHERE x.game=g.game "
                 "AND (x.at='' OR (x.at>=g.break_start AND x.at<g.break_end)) "
                 "ORDER BY x.at DESC LIMIT 1)")
        return [r[0] for r in self.db.execute(f"""
            SELECT c.id FROM cards c JOIN games g ON g.game=c.game
            WHERE NOT EXISTS (SELECT 1 FROM picks p WHERE p.game=c.game AND p.user=?)
            AND {query} ORDER BY c.at DESC,c.id DESC
        """, (user, now) if mode == "live" else (user,))]

    def issue(self, user, card, mode, now):
        if card not in self.available(user, mode, now):
            raise ValueError("This practice card is no longer available.")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO issued VALUES (?,?,?)", (user, card, mode))
        return self.board(card)

    def pick(self, user, card, mode, index, now):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute("SELECT 1 FROM issued WHERE user=? AND card=? AND mode=?",
                                   (user, card, mode)).fetchone():
                raise ValueError("Open the card before choosing.")
            board = self.board(card)
            game = f"{board.half.sport}:{board.half.event}"
            if self.db.execute("SELECT 1 FROM picks WHERE user=? AND game=?", (user, game)).fetchone():
                raise ValueError("Your first choice is already locked.")
            if card not in self.available(user, mode, now):
                raise ValueError("This offer expired or changed. Open the board again.")
            if not board.capture or not -1 <= index < len(board.capture.choices):
                raise ValueError("No such quoted side.")
            self.db.execute("INSERT INTO picks VALUES (?,?,?,?,?)", (user, game, card, index, mode))
        return self.result(user, card)

    def result(self, user, card):
        row = self.db.execute("""SELECT p.choice,p.mode,g.final FROM picks p JOIN games g USING(game)
                                 WHERE p.user=? AND p.card=?""", (user, card)).fetchone()
        if row is None:
            raise ValueError("No locked choice.")
        board = self.board(card)
        h, c = board.half, board.capture
        title = f"{row['mode'].title()} · {' @ '.join(h.abbr)}"
        if row["choice"] == -1:
            return f"{title}: Pass (ungraded)."
        q = c.choices[row["choice"]]
        text = f"{title}: {PERIODS[q.period]} · {q.label(h)} · {c.book} at {c.at}."
        if not row["final"]:
            return f"{text} Locked; waiting for final."
        grade, (a, b) = q.grade(json.loads(row["final"]))
        return f"{text} {grade} · period score {h.abbr[0]} {a}, {h.abbr[1]} {b}."

    def recent(self, user):
        return [self.result(user, r[0]) for r in self.db.execute(
            "SELECT card FROM picks WHERE user=? ORDER BY rowid DESC LIMIT 10", (user,))]

    def unsettled(self):
        return [r[0].split(":") for r in self.db.execute("SELECT game FROM games WHERE final IS NULL")]

    def reserve_photo(self, bot, user, digest, options):
        # Reserve before sending: Telegram can deliver a photo even if its response times out.
        with self.db:
            row = self.db.execute("""
                INSERT INTO practice_photos(bot,user,digest,options) VALUES (?,?,?,?)
                ON CONFLICT(bot,user,digest) DO NOTHING RETURNING id
            """, (bot, user, digest, json.dumps(options))).fetchone()
            if row is None:
                raise ValueError("Send already attempted for this image. Check the private chat; not resending.")
            return row["id"]

    def confirm_photo(self, card, message):
        with self.db:
            self.db.execute("UPDATE practice_photos SET message=? WHERE id=?", (message, card))

    def choose_photo(self, card, bot, user, message, choice):
        if choice not in (None, 1, 2):
            raise ValueError("Unknown practice option.")
        with self.db:
            row = self.db.execute("""
                UPDATE practice_photos SET choice=? WHERE id=? AND bot=? AND user=? AND message=?
                RETURNING options
            """, (choice, card, bot, user, message)).fetchone()
            if row is None:
                raise ValueError("This practice card is unavailable.")
            return json.loads(row["options"])

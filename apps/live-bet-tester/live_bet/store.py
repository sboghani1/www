"""Local SQLite state shared by the read-only watcher and the private bot."""
import json
import re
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
        self.path = Path(path)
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
            CREATE TABLE IF NOT EXISTS practice_groups (
              bot INTEGER, owner INTEGER, chat INTEGER CHECK(chat < 0), PRIMARY KEY(bot,owner,chat));
            CREATE TABLE IF NOT EXISTS linked_group_exception (
              bot INTEGER NOT NULL, owner INTEGER NOT NULL, chat INTEGER NOT NULL,
              channel INTEGER NOT NULL CHECK(channel < 0 AND channel != chat), PRIMARY KEY(bot,owner),
              FOREIGN KEY(bot,owner,chat) REFERENCES practice_groups(bot,owner,chat) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS picker_poll_target (
              bot INTEGER NOT NULL, owner INTEGER NOT NULL, chat INTEGER NOT NULL, title TEXT NOT NULL,
              PRIMARY KEY(bot,owner),
              FOREIGN KEY(bot,owner,chat) REFERENCES practice_groups(bot,owner,chat) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS picker_poll_cards (
              bot INTEGER NOT NULL, owner INTEGER NOT NULL, message INTEGER NOT NULL, chat INTEGER NOT NULL,
              game TEXT NOT NULL, digest TEXT NOT NULL, caption TEXT NOT NULL, question TEXT NOT NULL,
              description TEXT NOT NULL, options TEXT NOT NULL, reviewing INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(bot,owner,message),
              FOREIGN KEY(bot,owner,chat) REFERENCES practice_groups(bot,owner,chat) ON DELETE CASCADE);
            CREATE TABLE IF NOT EXISTS practice_group_posts (
              bot INTEGER, chat INTEGER, game TEXT, photo INTEGER NOT NULL REFERENCES practice_photos,
              message INTEGER, PRIMARY KEY(bot,chat,game));
            CREATE TABLE IF NOT EXISTS practice_ballots (
              bot INTEGER, game TEXT, chat INTEGER, user INTEGER, photo INTEGER NOT NULL REFERENCES practice_photos,
              choice INTEGER NOT NULL CHECK(choice IN (1,2)), picked_at TEXT,
              PRIMARY KEY(bot,game,chat,user));
            CREATE TABLE IF NOT EXISTS native_practice_polls (
              bot INTEGER NOT NULL, chat INTEGER NOT NULL, game TEXT NOT NULL,
              digest TEXT NOT NULL, poll_id TEXT, message INTEGER, PRIMARY KEY(bot,chat,game));
            CREATE UNIQUE INDEX IF NOT EXISTS native_poll_identity ON native_practice_polls(bot,poll_id);
            CREATE TABLE IF NOT EXISTS native_poll_events (
              id INTEGER PRIMARY KEY, bot INTEGER NOT NULL, poll_id TEXT NOT NULL, update_id INTEGER NOT NULL,
              voter_type TEXT NOT NULL CHECK(voter_type IN ('user','chat')), voter_id INTEGER NOT NULL,
              display_name TEXT NOT NULL, option_id INTEGER CHECK(option_id IN (0,1)),
              received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(bot,poll_id,update_id),
              FOREIGN KEY(bot,poll_id) REFERENCES native_practice_polls(bot,poll_id));
            CREATE INDEX IF NOT EXISTS native_events_by_voter
              ON native_poll_events(bot,poll_id,voter_type,voter_id,id);
            CREATE VIEW IF NOT EXISTS native_current_votes AS
              SELECT p.chat,p.game,e.* FROM native_poll_events e
              JOIN native_practice_polls p ON p.bot=e.bot AND p.poll_id=e.poll_id
              WHERE e.option_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM native_poll_events later WHERE later.bot=e.bot AND later.poll_id=e.poll_id
                AND later.voter_type=e.voter_type AND later.voter_id=e.voter_id AND later.id>e.id);
            CREATE TABLE IF NOT EXISTS native_reported_votes (
              bot INTEGER NOT NULL, poll_id TEXT NOT NULL, shown_name TEXT NOT NULL,
              attributed_name TEXT NOT NULL, option_id INTEGER NOT NULL CHECK(option_id IN (0,1)),
              displayed_time TEXT, source TEXT NOT NULL, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              PRIMARY KEY(bot,poll_id,shown_name), FOREIGN KEY(bot,poll_id) REFERENCES native_practice_polls(bot,poll_id));
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if "options" not in {r["name"] for r in self.db.execute("PRAGMA table_info(native_practice_polls)")}:
                self.db.execute("ALTER TABLE native_practice_polls ADD COLUMN options TEXT")
            if "display_name" not in {r["name"] for r in self.db.execute("PRAGMA table_info(practice_ballots)")}:
                self.db.execute("ALTER TABLE practice_ballots ADD COLUMN display_name TEXT")
            if "game" not in {r["name"] for r in self.db.execute("PRAGMA table_info(practice_photos)")}:
                self.db.execute("ALTER TABLE practice_photos ADD COLUMN game TEXT")
                # Old photos were sent only to the owner's DM. Keep both their callbacks
                # and prior choices, without inventing a game ID or historical timestamp.
                self.db.execute("""INSERT INTO practice_ballots(bot,game,chat,user,photo,choice)
                    SELECT bot,'photo:'||id,user,user,id,choice FROM practice_photos WHERE choice IS NOT NULL""")
                self.db.execute("UPDATE practice_photos SET choice=NULL WHERE choice IS NOT NULL")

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

    def picker_target(self, bot, owner):
        return self.db.execute("""SELECT t.chat,t.title FROM picker_poll_target t
            JOIN linked_group_exception e USING(bot,owner,chat)
            WHERE t.bot=? AND t.owner=?""", (bot, owner)).fetchone()

    def configure_picker_target(self, bot, owner, chat, title):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.pinned_channel(bot, owner, chat) is None or not title.strip():
                raise ValueError("Expected the verified, authorized discussion group and its title.")
            self.db.execute("""INSERT INTO picker_poll_target(bot,owner,chat,title) VALUES (?,?,?,?)
                ON CONFLICT(bot,owner) DO NOTHING""", (bot, owner, chat, title))
            target = self.picker_target(bot, owner)
            if target is None or (target["chat"], target["title"]) != (chat, title):
                raise ValueError("A different picker destination is configured; not changing it.")

    def save_picker_poll(self, bot, owner, message, chat, game, digest, caption, poll):
        with self.db:
            self.db.execute("""INSERT INTO picker_poll_cards
                (bot,owner,message,chat,game,digest,caption,question,description,options)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (bot, owner, message, chat, game, digest, caption,
                                                 poll.question, poll.description, json.dumps(poll.options)))

    def picker_poll(self, bot, owner, message):
        row = self.db.execute("""SELECT c.*,t.title FROM picker_poll_cards c
            JOIN picker_poll_target t USING(bot,owner,chat)
            JOIN linked_group_exception e USING(bot,owner,chat)
            WHERE c.bot=? AND c.owner=? AND c.message=?""", (bot, owner, message)).fetchone()
        if row is None:
            raise ValueError("No shareable card for this message and destination. Choose a game again.")
        return row

    def review_picker_poll(self, bot, owner, message, reviewing):
        with self.db:
            self.db.execute("UPDATE picker_poll_cards SET reviewing=? WHERE bot=? AND owner=? AND message=?",
                            (reviewing, bot, owner, message))

    def reserve_native_poll(self, bot, owner, chat, game, digest, options):
        if not re.fullmatch(r"(nba|nfl):[0-9]+", game):
            raise ValueError("Expected an NBA/NFL ESPN game key.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.group_allowed(bot, owner, chat):
                raise ValueError("Group is not authorized.")
            added = self.db.execute("""INSERT INTO native_practice_polls(bot,chat,game,digest,options)
                VALUES (?,?,?,?,?) ON CONFLICT(bot,chat,game) DO NOTHING""",
                                    (bot, chat, game, digest, json.dumps(options))).rowcount
            if not added:
                raise ValueError("Native poll already attempted for this game in this group; not resending.")

    def confirm_native_poll(self, bot, chat, game, message, poll_id):
        with self.db:
            changed = self.db.execute("""UPDATE native_practice_polls SET message=?,poll_id=?
                WHERE bot=? AND chat=? AND game=? AND poll_id IS NULL AND message IS NULL""",
                                      (message, poll_id, bot, chat, game)).rowcount
            if not changed:
                raise ValueError("No pending native poll receipt; check the chat, do not resend.")

    def native_poll_chat(self, bot, owner, poll_id):
        row = self.db.execute("""SELECT p.chat FROM native_practice_polls p
            JOIN practice_groups g ON g.bot=p.bot AND g.chat=p.chat
            WHERE p.bot=? AND p.poll_id=? AND g.owner=? AND p.message IS NOT NULL""",
                              (bot, poll_id, owner)).fetchone()
        return row["chat"] if row else None

    def record_poll_answer(self, bot, owner, poll_id, update_id, voter_type, voter_id, name, option_ids):
        if len(option_ids) > 1 or any(i not in (0, 1) for i in option_ids):
            raise ValueError("Expected a single answer or a retraction on a two-option practice poll.")
        with self.db:
            self.db.execute("""INSERT INTO native_poll_events
                (bot,poll_id,update_id,voter_type,voter_id,display_name,option_id)
                SELECT p.bot,p.poll_id,?,?,?,?,? FROM native_practice_polls p
                JOIN practice_groups g ON g.bot=p.bot AND g.chat=p.chat
                WHERE p.bot=? AND p.poll_id=? AND g.owner=? AND p.message IS NOT NULL
                ON CONFLICT(bot,poll_id,update_id) DO NOTHING""",
                            (update_id, voter_type, voter_id, name, option_ids[0] if option_ids else None,
                             bot, poll_id, owner))

    def set_group(self, bot, owner, chat, *, enabled):
        with self.db:
            if enabled:
                self.db.execute("INSERT OR IGNORE INTO practice_groups VALUES (?,?,?)", (bot, owner, chat))
            else:
                self.db.execute("DELETE FROM practice_groups WHERE bot=? AND owner=? AND chat=?", (bot, owner, chat))

    def group_allowed(self, bot, owner, chat):
        return self.db.execute("SELECT 1 FROM practice_groups WHERE bot=? AND owner=? AND chat=?",
                               (bot, owner, chat)).fetchone() is not None

    def pinned_channel(self, bot, owner, chat):
        row = self.db.execute("SELECT channel FROM linked_group_exception WHERE bot=? AND owner=? AND chat=?",
                              (bot, owner, chat)).fetchone()
        return row["channel"] if row else None

    def authorize_linked_group(self, bot, owner, chat, channel):
        """Called locally after the operator verifies the approved group and its current link."""
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO practice_groups VALUES (?,?,?)", (bot, owner, chat))
            self.db.execute("""INSERT INTO linked_group_exception VALUES (?,?,?,?)
                               ON CONFLICT(bot,owner) DO NOTHING""", (bot, owner, chat, channel))
            if self.pinned_channel(bot, owner, chat) != channel:
                raise ValueError("A different group/channel pair is pinned; revoke it before authorizing another.")

    def reserve_group_post(self, bot, owner, source_message, chat, game):
        if not re.fullmatch(r"(nba|nfl):[0-9]+", game):
            raise ValueError("Use the ESPN game key, e.g. nfl:401873139.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.group_allowed(bot, owner, chat):
                raise ValueError("Authorize this private group with /allowgroup first.")
            photo = self.db.execute("SELECT id,options,game FROM practice_photos WHERE bot=? AND user=? AND message=?",
                                    (bot, owner, source_message)).fetchone()
            if photo is None:
                raise ValueError("Reply to the original practice photo in your bot DM.")
            if photo["game"] is not None and photo["game"] != game:
                raise ValueError("This practice photo already belongs to a different game.")
            card = photo["id"]
            if photo["game"] is None:
                # Linking an existing DM must preserve its pick, not create a second
                # result for a game already linked to another DM photo.
                if self.db.execute("SELECT 1 FROM practice_photos WHERE bot=? AND user=? AND game=?",
                                   (bot, owner, game)).fetchone():
                    raise ValueError("Share the original DM photo already linked to this game.")
                self.db.execute("UPDATE practice_photos SET game=? WHERE id=?", (game, card))
                self.db.execute("UPDATE practice_ballots SET game=? WHERE photo=?", (game, card))
            row = self.db.execute("""INSERT INTO practice_group_posts(bot,chat,game,photo) VALUES (?,?,?,?)
                ON CONFLICT(bot,chat,game) DO NOTHING RETURNING photo""", (bot, chat, game, card)).fetchone()
            if row is None:
                raise ValueError("Send already attempted for this game in this group. Check the chat; not resending.")
            return card, json.loads(photo["options"])

    def confirm_group_post(self, card, chat, message):
        with self.db:
            self.db.execute("UPDATE practice_group_posts SET message=? WHERE photo=? AND chat=?", (message, card, chat))

    def group_post(self, bot, owner, chat, game):
        row = self.db.execute("""
            SELECT g.photo,g.message,p.options FROM practice_group_posts g
            JOIN practice_photos p ON g.photo=p.id
            JOIN practice_groups a ON a.bot=g.bot AND a.chat=g.chat AND a.owner=p.user
            WHERE g.bot=? AND a.owner=? AND g.chat=? AND g.game=? AND g.message IS NOT NULL
        """, (bot, owner, chat, game)).fetchone()
        if row is None:
            raise ValueError("No confirmed practice card for that game in an authorized group.")
        return row["photo"], row["message"], json.loads(row["options"])

    def voter_roster(self, bot, owner, card, chat, viewer):
        # The deep link locates a post, never authorizes a viewer. Gate the
        # roster in the same read that returns the ballots (including on Undo).
        rows = self.db.execute("""
            SELECT p.options,g.game,b.choice,b.display_name,b.user=? AS mine
              FROM practice_group_posts g
              JOIN practice_photos p ON p.id=g.photo AND p.bot=g.bot
              JOIN practice_groups a ON a.bot=g.bot AND a.chat=g.chat AND a.owner=p.user
              JOIN practice_ballots b ON b.bot=g.bot AND b.chat=g.chat AND b.game=g.game AND b.photo=g.photo
             WHERE g.bot=? AND p.user=? AND g.photo=? AND g.chat=? AND g.message IS NOT NULL
               AND EXISTS (SELECT 1 FROM practice_ballots v WHERE v.bot=g.bot AND v.chat=g.chat
                           AND v.game=g.game AND v.photo=g.photo AND v.user=?)
             ORDER BY b.choice,b.display_name COLLATE NOCASE,b.user
        """, (viewer, bot, owner, card, chat, viewer)).fetchall()
        if not rows:
            return None
        sides = [[] for _ in range(2)]
        for r in rows:
            name = r["display_name"] or "Anonymous picker"
            sides[r["choice"] - 1].append(name + (" (you)" if r["mine"] else ""))
        return rows[0]["game"], list(zip(json.loads(rows[0]["options"]), sides, strict=True))

    def choose_photo(self, card, bot, user, message, choice, *, chat=None, display_name=None):
        if choice not in (None, 1, 2):
            raise ValueError("Unknown practice option.")
        chat = user if chat is None else chat
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("""
                SELECT p.options,COALESCE(p.game,'photo:'||p.id) AS game FROM practice_photos p
                WHERE p.id=? AND p.bot=? AND ((p.user=? AND p.user=? AND p.message=?) OR EXISTS (
                  SELECT 1 FROM practice_group_posts g JOIN practice_groups a
                    ON a.bot=g.bot AND a.chat=g.chat AND a.owner=p.user
                  WHERE g.photo=p.id AND g.chat=? AND g.message=?))
            """, (card, bot, user, chat, message, chat, message)).fetchone()
            if row is None:
                raise ValueError("This practice card is unavailable.")
            key = (bot, row["game"], chat, user)
            if choice is None:
                self.db.execute("DELETE FROM practice_ballots WHERE bot=? AND game=? AND chat=? AND user=?", key)
            else:
                self.db.execute("""INSERT INTO practice_ballots(bot,game,chat,user,photo,choice,picked_at,display_name)
                    VALUES (?,?,?,?,?,?,CURRENT_TIMESTAMP,?)
                    ON CONFLICT(bot,game,chat,user) DO UPDATE SET photo=excluded.photo,
                    choice=excluded.choice,picked_at=excluded.picked_at,display_name=excluded.display_name""",
                                (*key, card, choice, display_name if chat < 0 else None))
            return json.loads(row["options"])

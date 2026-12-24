import argparse
import json
import logging
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from .card import png, prompt
from .espn import SPORTS, break_window, espn, final_score, half, halftime, nfl_snapshot
from .markets import archive_rows, archived, manual
from .store import Board, Store
from .watch import load_summary, settle, tick

ET = ZoneInfo("America/New_York")


def slate_date(text):
    return datetime.strptime(text, "%Y%m%d").strftime("%Y%m%d")


def parser():
    p = argparse.ArgumentParser(description="Live Bet Tester: private halftime practice, no wagers.")
    p.add_argument("--db", type=Path, default=Path(os.getenv("LIVE_BET_DB", "live-bet.sqlite3")))
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd in ("slate", "watch"):
        s = sub.add_parser(cmd, help="List a slate" if cmd == "slate" else "Capture and settle a dated slate")
        s.add_argument("sport", choices=SPORTS)
        s.add_argument("--date", type=slate_date, default=datetime.now(ET).strftime("%Y%m%d"))
        if cmd == "watch":
            s.add_argument("--nba-root", type=Path, default=Path("/var/lib/nba-live-odds"))
            s.add_argument("--once", action="store_true")
    sub.add_parser("games", help="List NBA and NFL games that have started but not finished")
    first = sub.add_parser("first-half-card", help="Render the same first-half PNG as the Telegram game button")
    first.add_argument("sport", choices=SPORTS)
    first.add_argument("event")
    first.add_argument("--out", type=Path, required=True)
    for cmd in ("preview", "import"):
        s = sub.add_parser(cmd, help="Render locally without writing the DB" if cmd == "preview"
                           else "Import a replay or an observed halftime quote")
        s.add_argument("sport", choices=SPORTS)
        s.add_argument("event", help="ESPN event ID")
        s.add_argument("--summary", type=Path, help="local ESPN summary JSON instead of network")
        opts = s.add_mutually_exclusive_group()
        opts.add_argument("--manual", type=Path, help="operator's timestamped quote observation")
        opts.add_argument("--archive", type=Path, help="NBA collector captures.jsonl (raw/ beside it)")
        if cmd == "preview":
            s.add_argument("--out", type=Path, required=True)
    sub.add_parser("settle", help="Refresh unsettled games from ESPN")
    poll = sub.add_parser("send-poll", help="Send one explicitly approved, tracked native group poll")
    poll.add_argument("chat", type=int)
    poll.add_argument("game", help="ESPN game key, e.g. nba:401910171")
    poll.add_argument("image", type=Path)
    poll.add_argument("question")
    poll.add_argument("description")
    poll.add_argument("first", help="Option 1")
    poll.add_argument("second", help="Option 2")
    dest = sub.add_parser("picker-poll-target", help="Enable the owner DM send button for one already-pinned private group")
    dest.add_argument("chat", type=int)
    dest.add_argument("title", help="Exact live group title, not a lookup by name")
    keychain = sub.add_parser("keychain-setup", help="Enroll the bot token once in macOS login Keychain")
    keychain.add_argument("username")
    keychain.add_argument("--replace", action="store_true", help="Explicitly replace a rotated token")
    bot = sub.add_parser("bot", help="Explicitly start private Telegram long polling")
    action = bot.add_mutually_exclusive_group()
    action.add_argument("--send-practice", nargs=4, metavar=("PNG", "CAPTION", "OPTION_1", "OPTION_2"),
                     help="Send one approved practice photo to the private user and handle choices / Undo")
    action.add_argument("--refresh-group-card", nargs=2, metavar=("CHAT_ID", "SPORT:EVENT_ID"),
                        help="Refresh one existing group keyboard from saved votes without sending a photo")
    return p


def execute(a):
    if a.cmd == "games":
        from .game_picker import live_games
        games, warnings = live_games()
        for g in games:
            print(g.sport, g.event, g.label)
        for warning in warnings:
            print(warning, file=sys.stderr)
        if not games:
            print("No in-progress games found on the available scoreboards.")
        return
    if a.cmd == "first-half-card":
        from .game_picker import first_half_card
        image, caption, _ = first_half_card(a.sport, a.event, a.db.parent / "first-half-cache")
        a.out.write_bytes(image)
        print(caption, a.out, sep="\n")
        return
    if a.cmd == "keychain-setup":
        import asyncio
        from .keychain import enroll
        asyncio.run(enroll(a.username, a.replace))
        return
    if a.cmd in {"preview", "import"}:
        if not a.event.isdecimal():
            raise ValueError("use a numeric ESPN event ID")
        s = json.loads(a.summary.read_text()) if a.summary else load_summary(a.sport, a.event)
        h = half(s, a.sport, a.event, fetch_nfl=None if a.summary else nfl_snapshot)
        now = datetime.now(UTC)
        cap = None
        live = halftime(s["header"]["competitions"][0]["status"])
        if a.manual:
            data = json.loads(a.manual.read_text())
            if a.cmd == "import" and (s.get("test_fixture") or data.get("test_fixture")):
                raise ValueError("synthetic examples are preview/test only")
            cap = manual(data, s, h, now)
        if a.archive:
            if a.sport != "nba":
                raise ValueError("--archive is for the NBA collector only")
            rows = archive_rows(a.archive).get(a.event)
            if not rows:
                raise ValueError("no eligible halftime row for this event")
            for row in rows[:1] if live else rows:
                try:
                    cap = archived(a.archive, row, s, h, now)
                    break
                except (KeyError, ValueError, OSError) as exc:
                    logging.warning("Rejected archive row %s: %s", row["captured_utc"], exc)
            if not cap:
                raise ValueError("no verified active halftime markets in archive")
        if a.cmd == "import":
            if s.get("test_fixture"):
                raise ValueError("synthetic examples are preview/test only")
            store = Store(a.db)
            card = store.save(h, cap, final=final_score(s), window=break_window(s, a.sport),
                              live=live, refresh_stats=cap is None)
            print(f"Saved card {card} in {a.db}; " + (f"{len(cap.choices)} sides" if cap else "stats only"))
        else:
            caption, rows = prompt(Board(0, h, cap), "preview")
            a.out.write_bytes(png(h))
            print(caption, *(" | ".join(x for x, _ in row) for row in rows), str(a.out), sep="\n")
        return
    if a.cmd == "slate":
        events = espn(a.sport, "scoreboard", dates=a.date)["events"]
        print(f"{a.sport.upper()} {a.date} · {len(events)} games")
        for e in events:
            print(e["id"], e["date"], e["shortName"], e["status"]["type"]["name"])
        return
    store = Store(a.db)
    if a.cmd == "bot":
        from .bot import run
        target = a.refresh_group_card
        run(store, a.send_practice, (int(target[0]), target[1]) if target else None)
    elif a.cmd == "send-poll":
        import asyncio
        from .bot import send_native_poll
        asyncio.run(send_native_poll(store, a.chat, a.game, a.image, a.question, a.description, a.first, a.second))
    elif a.cmd == "picker-poll-target":
        import asyncio
        from .bot import configure_poll_button
        asyncio.run(configure_poll_button(store, a.chat, a.title))
    elif a.cmd == "settle":
        for sport, event in store.unsettled():
            if settle(store, sport, event, load_summary(sport, event)):
                print(f"Settled {sport} {event}")
    elif a.cmd == "watch":
        path = a.nba_root / "nba" / a.date / "captures.jsonl"
        while True:
            try:
                cards, done = tick(store, a.sport, a.date, path)
                print(f"{a.sport} {a.date}: captured cards {cards or 'none'}", flush=True)
                if a.once or done:
                    return
            except HTTPError as exc:
                if exc.code in (401, 403, 429) or a.once:
                    raise
                logging.warning("HTTP %s; retrying next poll", exc.code)
            except (TimeoutError, ConnectionError) as exc:
                if a.once:
                    raise
                logging.warning("Network error: %s; retrying next poll", exc)
            time.sleep(60)


def main():
    os.umask(0o077)
    args = parser().parse_args()
    try:
        execute(args)
    except (ValueError, KeyError, IndexError, OSError) as exc:
        sys.exit(f"live-bet-tester: {exc}")


if __name__ == "__main__":
    main()

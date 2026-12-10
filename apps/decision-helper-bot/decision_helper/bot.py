from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatType
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .bait import (
    ALERT_MOVE,
    spread_point,
    book_of,
    encode_line,
    format_new_bait,
    new_bait_keyboard,
    format_path,
    has_line,
    line_path,
    side_label,
    BaitStore,
    check_label,
    scheduled_move,
    board_keyboard,
    confirmation_keyboard,
    decode_line,
    describe_bait,
    format_bait_stats,
    format_board,
    format_confirmation,
    format_latest,
    latest_keyboard,
    side_buttons,
    side_quote,
)
from .guesses import (
    GUESS_MOVE,
    LAST_CHANCE,
    GuessStore,
    format_answer,
    format_guess_stats,
    format_last_chance,
    format_bait_question,
    format_question,
    misclick_button,
    question_keyboard,
    reference_side,
    spread_for,
)
from .outbox import SEND_GAP, Outbox
from .books import (
    ODDS_READ_ERRORS,
    RETRY_EVERY,
    parse_betonline,
    SCHEDULE_EVERY,
    BookStore,
    OddsClient,
    describe_odds_error,
    format_book_stats,
    format_divergence,
    match_game,
)
from .claude import ClaudeClient
from .config import Config
from .espn import EspnClient, match_final
from .lines import SheetLines
from .markets import match_event
from .models import (
    FinalGame,
    MarketEvent,
    other_side,
    parse_timestamp,
    pick_edge,
    pick_expected_gap,
    team_matches,
    timestamp,
    utc_now,
)
from .pickers import PickerFeed, PickerRecords, format_views, signature
from .store import DecisionStore
from .transcribe import WhisperTranscriber


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("decision_helper")
Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]
EASTERN = ZoneInfo("America/New_York")
CANDIDATE_WINDOW = timedelta(days=8)
STARTED_LOOKBACK_DAYS = 3
HISTORIC_LINES_AFTER = timedelta(minutes=10)
PACIFIC = ZoneInfo("America/Los_Angeles")
# The bait board's BetOnline fallback is read twice a day (Pacific).
BETONLINE_TIMES = (time(0, 0), time(15, 0), time(20, 0))
# A failed BetOnline read (a rejected key, an outage) is retried after 5
# minutes, then 10, 20, ... up to an hour, instead of on every job tick.
BETONLINE_RETRY_FIRST = timedelta(minutes=5)
BETONLINE_RETRY_MAX = timedelta(hours=1)
# Bait messages wait out the night (Pacific); what changed is sent together
# when quiet hours end.
BAIT_DAYS = 3  # today and the next two days (ET) on /bait and in 🆕 messages
QUIET_START = time(23, 0)
QUIET_END = time(9, 0)
# New games are announced together once the book stops adding them for a
# while (a slate posts over minutes), or after an hour at most.
NEW_BAIT_SETTLE = timedelta(minutes=15)
NEW_BAIT_MAX_WAIT = timedelta(hours=1)
NEW_BAIT_EVERY = timedelta(minutes=5)
LEARNING_HOUR = 9  # Eastern; a day's learnings run the next morning
LEARNING_RETRY = timedelta(minutes=30)
LEARNING_REVIEW_ATTEMPTS = 3  # a late day still waits on reviews until they fail this often
TELEGRAM_LIMIT = 4096
SUMMARY_DAY_ROLLOVER = timedelta(hours=6)  # a 1 AM summary is about yesterday
AUDIO_SUFFIXES = {
    "audio/aac": ".aac",
    "audio/flac": ".flac",
    "audio/m4a": ".m4a",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/x-m4a": ".m4a",
    "audio/x-wav": ".wav",
}
HELP_TEXT = (
    "I'm Bell. Send a voice note (or text) with your NFL/NBA thoughts — "
    "winners, spreads, and totals. For each voice note I ask whether to "
    "parse it or trash it. I just confirm what I recorded. Send as many notes "
    "per game as you like: your latest side is your decision, earlier ones "
    "form its path, and thoughts without a side are attached to the game. "
    "I track BetOnline lines and grade and review every game quietly; see "
    "/stats. Each morning I study the previous day's thoughts and results "
    "for learnings (/learnings) and use them in my opinions. Each saved note has Reparse and Remove buttons, and I keep "
    "your audio and its transcript so notes can be reparsed later.\n\n"
    "🧾 End of day: send a summary of the bets you actually placed and why, "
    "and tap \"Parse as end of day\" (or just start the note or text with "
    "\"End of day summary\"). Those become your bets, compared against your leans; I ask "
    "about any recorded bet the summary leaves out.\n\n"
    "/games - today's and tomorrow's games; tap one for my opinion\n"
    "/recent - latest 10 picks and leans\n"
    "/stats - record, calibration, closing-line value, process, biases\n"
    "/learnings [YYYY-MM-DD] - what a day of decisions taught (latest by "
    "default; I write one each morning at 9 ET)\n"
    "/reparse - re-run parsing on your latest note, or reply /reparse to "
    "any of your notes\n"
    "/void <id-prefix> - remove a mis-parsed open pick\n\n"
    "🎣 Bait: /bait shows the day's NBA lines; tap the side that looks too "
    "easy to pass up. Tag why or reply to my confirmation with a reason "
    "(optional). Tap 🔄 Latest line later: if the number moved, take the bait "
    "again or pass. /baitstats shows which kinds of bait win and lose."
)


def choice_keyboard(entry_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🧠 Parse", callback_data=f"parse:{entry_id}"),
                InlineKeyboardButton("🗑 Trash", callback_data=f"trash:{entry_id}"),
            ],
            [
                InlineKeyboardButton(
                    "🧾 Parse as end of day", callback_data=f"summary:{entry_id}"
                ),
            ],
        ]
    )


def omitted_keyboard(pick_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Still a bet", callback_data=f"keepbet:{pick_id}"),
                InlineKeyboardButton("↩️ It was a lean", callback_data=f"waslean:{pick_id}"),
            ]
        ]
    )


SUMMARY_TEXT = re.compile(r"^\W*end[\s-]*of[\s-]*(the[\s-]*)?day\b", re.IGNORECASE)


def remove_keyboard(entry_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔁 Reparse", callback_data=f"reparse:{entry_id}"),
                InlineKeyboardButton("🗑 Remove this note", callback_data=f"remove:{entry_id}"),
            ]
        ]
    )


def projection(pick: dict[str, Any], low: float, high: float | None) -> str:
    """The projected result in words: 'Wizards by 10', 'Suns within 8',
    '235 total'."""
    high = low if high is None else high
    if pick["pick_type"] == "total":
        return f"{low:g} total" if low == high else f"{low:g}-{high:g} total"
    selection = short_team(pick["selection"])
    if high <= 0:
        team = selection
    elif low >= 0:
        team = short_team(
            other_side(pick["pick_type"], pick["selection"], pick["away_team"], pick["home_team"])
        )
    else:
        return f"{selection} {low:+g} to {high:+g}"
    a, b = sorted((abs(low), abs(high)))
    return f"{team} by {a:g}" if a == b else f"{team} by {a:g}-{b:g}"


def describe_pick(pick: dict[str, Any]) -> str:
    matchup = f"{pick['away_team']} @ {pick['home_team']}"
    if pick["pick_type"] == "winner":
        detail = f"{pick['selection']} to win"
    elif pick["pick_type"] == "spread":
        line = pick["line"]
        detail = (
            f"{pick['selection']} {line:+g}"
            if line is not None
            else f"{pick['selection']} spread (no line)"
        )
    else:
        line = pick["line"]
        detail = (
            f"{pick['selection']} {line:g}"
            if line is not None
            else f"{pick['selection']} (no total)"
        )
    if pick["line_source"] == "market":
        detail += (
            " [BetOnline close]"
            if pick.get("logged_after_start")
            else " [BetOnline line]"
        )
    if pick.get("logged_after_start"):
        detail += " [logged after start]"
    if pick["price_at_pick"] is not None:
        detail += f" ({pick['price_at_pick']:+d})"
    spread = pick.get("spread_at_pick")
    if spread is not None and not (
        pick["pick_type"] == "spread" and pick["line"] == spread
    ):
        number = "pk" if spread == 0 else f"{short_team(pick['spread_team'])} {spread:+g}"
        detail += f" [BetOnline spread {number}]"
    expected = pick.get("expected_line")
    if expected is not None:
        if pick["pick_type"] == "total":
            detail += f" [you expected {expected:g}"
            unit = "higher", "lower"
        else:
            detail += f" [you expected {short_team(pick['selection'])} {expected:+g}"
            unit = "more points", "fewer points"
        gap = pick_expected_gap(pick)
        if gap:
            detail += f"; BetOnline {abs(gap):g} {unit[0] if gap > 0 else unit[1]}"
        detail += "]"
    elif pick.get("expected_line_words"):
        detail += f" [you expected: “{pick['expected_line_words']}”]"
    low, high = pick.get("my_line_low"), pick.get("my_line_high")
    if low is not None:
        detail += f" [you project {projection(pick, low, high)}]"
        edge = pick_edge(pick)
        if edge is not None and edge < 0:
            other = other_side(
                pick["pick_type"], pick["selection"], pick["away_team"], pick["home_team"]
            )
            detail += f" ⚠️ your projection favors {short_team(other)} by {-edge:g} at this line"
        elif edge == 0:
            detail += " ⚠️ no gap between your projection and this line"
    confidence = ""
    if pick["confidence_probability"] is not None:
        confidence = f" · {pick['confidence_probability']:.0%}"
    elif pick["confidence_label"]:
        confidence = f" · {pick['confidence_label']}"
    label = "Lean · " if pick.get("commitment") == "lean" else "Bet · "
    if pick.get("role") == "superseded":
        label = "↩ Earlier view · " + label
    return (
        f"{pick['id'][:8]} · {label}{pick['sport'].upper()} · {matchup}: "
        f"{detail}{confidence}"
    )


def format_saved(
    picks: list[dict[str, Any]],
    notes: list[dict[str, Any]],
    transcript: str,
    passes: list[dict[str, Any]] | None = None,
    *,
    flag_missing: bool = True,
) -> str:
    passes = passes or []
    excerpt = " ".join(transcript.split())
    if len(excerpt) > 600:
        excerpt = excerpt[:597] + "..."
    lines = [f"📝 Heard: “{excerpt}”", ""]
    if picks:
        finals = [pick for pick in picks if pick.get("role") != "superseded"]
        committed = sum(pick.get("commitment") != "lean" for pick in finals)
        counts = []
        if committed:
            counts.append(f"{committed} bet(s)")
        if len(finals) - committed:
            counts.append(f"{len(finals) - committed} lean(s)")
        earlier = len(picks) - len(finals)
        if earlier:
            counts.append(f"{earlier} earlier view(s) you moved off")
        lines.append(f"✅ Saved {', '.join(counts)}:")
        lines.extend(f"• {describe_pick(pick)}" for pick in picks)
    elif not notes and not passes:
        lines.append(
            "No NFL/NBA games, sides, or totals were found in that note."
        )
    if passes:
        if picks:
            lines.append("")
        lines.append("🚫 Passed (earlier views on these no longer count):")
        lines.extend(
            f"• {item['sport'].upper()} · {item['away_team']} @ "
            f"{item['home_team']} {item['market']}"
            + (f": {item['reasoning']}" if item["reasoning"] else "")
            for item in passes
        )
    if notes:
        if picks or passes:
            lines.append("")
        lines.append(f"📎 Attached {len(notes)} note(s) to games:")
        for note in notes:
            label = (
                "after the result, not counted"
                if note["kind"] == "hindsight"
                else "context"
            )
            lines.append(
                f"• {note['sport'].upper()} · {note['away_team']} @ "
                f"{note['home_team']} ({label}): {note['summary']}"
            )
    missing = [
        pick
        for pick in picks
        if flag_missing
        and pick.get("role") != "superseded"
        and pick["pick_type"] != "total"
        and pick.get("expected_line") is None
    ]
    if missing:
        lines.append("")
        lines.append("❓ No expected spread heard:")
        for pick in missing:
            said = pick.get("expected_line_words")
            lines.append(
                f"• {pick['away_team']} @ {pick['home_team']}"
                + (f" (you said “{said}”)" if said else "")
            )
        lines.append("If you had one, send an updated note with it.")
    return "\n".join(lines)


def short_team(name: str) -> str:
    return name.split()[-1] if name else name


def describe_lines(event: MarketEvent) -> str:
    parts = []
    for team in (event.away_team, event.home_team):
        quote = event.markets.get(f"spread:{team}")
        if quote is not None and quote.point is not None and quote.point < 0:
            parts.append(f"{short_team(team)} {quote.point:+g}")
            break
    else:
        quote = event.markets.get(f"spread:{event.home_team}")
        if quote is not None and quote.point == 0:
            parts.append("pk")
    total = event.markets.get("total:Over")
    if total is not None and total.point is not None:
        parts.append(f"o/u {total.point:g}")
    return ", ".join(parts) or "no BetOnline line yet"


def games_keyboard(events: list[MarketEvent]) -> InlineKeyboardMarkup:
    rows = []
    for event in events:
        start = parse_timestamp(event.commence_time).astimezone(EASTERN)
        label = (
            f"{start:%a %-I:%M%p} {event.sport.upper()} "
            f"{short_team(event.away_team)} @ {short_team(event.home_team)}"
        )
        rows.append(
            [
                InlineKeyboardButton(
                    label, callback_data=f"game:{event.sport}:{event.id}"[:64]
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def format_games(events: list[MarketEvent], now: datetime) -> str:
    lines = ["🗓 Today's and tomorrow's games (BetOnline). Tap one for my take:"]
    for event in events:
        start = parse_timestamp(event.commence_time)
        status = " · started" if start <= now else ""
        lines.append(
            f"• {start.astimezone(EASTERN):%a %-I:%M %p} {event.sport.upper()} "
            f"{event.away_team} @ {event.home_team}: {describe_lines(event)}"
            f"{status}"
        )
    return "\n".join(lines)


def format_opinion(event: MarketEvent, opinion: Any) -> str:
    confidence = (
        f" ({opinion.confidence_probability:.0%})"
        if opinion.confidence_probability is not None
        else ""
    )
    lines = [
        f"🎯 {event.sport.upper()} · {event.away_team} @ {event.home_team}",
        f"Lines: {describe_lines(event)}",
        "",
        f"🔍 Your view: {opinion.critique}",
        "",
        f"💡 Bell's call{confidence}: {opinion.recommendation}",
    ]
    if opinion.watch_for:
        lines.append(f"👀 Watch for: {opinion.watch_for}")
    return "\n".join(lines)


def eastern_day(commence_time: str) -> str:
    return parse_timestamp(commence_time).astimezone(EASTERN).date().isoformat()


def actual_outcome(
    decision: dict[str, Any], home_team: str, final: FinalGame | None
) -> dict[str, int] | None:
    """The selection's final margin, or the game's total points."""
    if final is None:
        return None
    if decision["pick_type"] == "total":
        return {"total_points": final.away_score + final.home_score}
    margin = final.home_score - final.away_score
    if not team_matches(decision["selection"], home_team):
        margin = -margin
    return {"selection_margin": margin}


def format_learning(learning: dict[str, Any]) -> str:
    lines = [f"📓 Learnings for {learning['day']}", "", learning["summary"]]

    def bullets(title: str, items: list[str]) -> None:
        if items:
            lines.extend(["", title, *(f"• {item}" for item in items)])

    def para(title: str, text: str) -> None:
        if text:
            lines.extend(["", f"{title} {text}"])

    bullets("✅ Worked", learning["worked"])
    bullets("❌ Didn't work", learning["did_not_work"])
    para("🔢 Your number vs BetOnline:", learning["my_number_vs_market"])
    para("🔄 Flips:", learning["flips"])
    para("🎯 Calibration:", learning["calibration"])
    para("👥 Pickers vs your number:", learning.get("picker_signals", ""))
    para("📏 Earlier rules:", learning["earlier_rules_followed"])
    bullets("🧪 Rules to try", learning["rules_to_try"])
    text = "\n".join(lines)
    return text if len(text) <= TELEGRAM_LIMIT else text[: TELEGRAM_LIMIT - 1] + "…"


def format_stats(
    stats: dict[str, Any],
    bets: dict[str, Any] | None = None,
    flips: dict[str, Any] | None = None,
) -> str:
    lines = [
        "📊 Bell decision report",
        *_stats_section("All decisions (bets and leans)", stats),
    ]
    if bets is not None and bets["total"]:
        lines.extend(["", *_stats_section("Bets only", bets)])
    if flips is not None and flips["final_position_record"] != "0-0-0":
        lines.extend(
            [
                "",
                "— Changing sides —",
                (
                    f"Flips: {flips['flips']} · helped {flips['helped']}, "
                    f"hurt {flips['hurt']}, no difference "
                    f"{flips['no_difference']}"
                ),
                (
                    f"First view {flips['first_view_record']} vs final "
                    f"position {flips['final_position_record']} (W-L-P)"
                ),
            ]
        )
    return "\n".join(lines)


def _stats_section(title: str, stats: dict[str, Any]) -> list[str]:
    decided = stats["wins"] + stats["losses"]
    lines = [
        f"— {title} —",
        (
            f"Record: {stats['wins']}-{stats['losses']}-{stats['pushes']}"
            + (
                f" ({stats['wins'] / decided:.0%})"
                if decided
                else ""
            )
            + f" · open: {stats['open']}"
        ),
    ]
    if stats["brier"] is not None:
        lines.append(
            f"Calibration (Brier, lower is better): {stats['brier']:.3f} "
            f"across {stats['calibrated_count']} pick(s) with stated "
            "confidence; 0.250 is coin-flip guessing"
        )
    else:
        lines.append(
            "Calibration: state a percentage (e.g. “65% on this”) to track it"
        )
    if stats["clv_count"]:
        lines.append(
            f"Beat the closing line: {stats['positive_clv']}/"
            f"{stats['clv_count']} (avg {stats['clv_average']:+.2f})"
        )
    if stats["process_average"] is not None:
        lines.append(f"Average process score: {stats['process_average']:.1f}/5")
    if stats["biases"]:
        lines.append(
            "Recurring bias flags: "
            + ", ".join(f"{tag} ×{count}" for tag, count in stats["biases"])
        )
    return lines


def telegram_audio(message: Any) -> tuple[Any, str, str] | None:
    if message.voice:
        mime = str(message.voice.mime_type or "audio/ogg").lower()
        return message.voice, "voice", AUDIO_SUFFIXES.get(mime, ".ogg")
    if message.audio:
        mime = str(message.audio.mime_type or "audio/mpeg").lower()
        return message.audio, "audio", AUDIO_SUFFIXES.get(mime, ".audio")
    if message.document:
        mime = str(message.document.mime_type or "").lower()
        if mime.startswith("audio/"):
            return (
                message.document,
                "document",
                AUDIO_SUFFIXES.get(mime, ".audio"),
            )
    return None


def with_lines(game: MarketEvent, line: MarketEvent | None) -> MarketEvent:
    """``game`` with BetOnline markets keyed by its own (ESPN) team names."""
    if line is None:
        return game
    names = {line.away_team: game.away_team, line.home_team: game.home_team}
    markets = {}
    for key, quote in line.markets.items():
        market, _, selection = key.partition(":")
        markets[f"{market}:{names.get(selection, selection)}"] = quote
    return replace(game, markets=markets)


def in_quiet_hours(now: datetime) -> bool:
    local = now.astimezone(PACIFIC).time()
    return local >= QUIET_START or local < QUIET_END


def without_game(markup: Any, event_id: str) -> InlineKeyboardMarkup | None:
    """``markup`` minus the rows for one game, so tapping a game in the
    morning catch-up leaves the other games' buttons."""
    rows = [
        row
        for row in getattr(markup, "inline_keyboard", None) or []
        if not any(
            str(button.callback_data).startswith(("bait:", "baitre:", "baitpass:"))
            and event_id.startswith(str(button.callback_data).split(":", 3)[-1])
            for button in row
        )
    ]
    return InlineKeyboardMarkup(rows) if rows else None


def betonline_slot(now: datetime) -> datetime:
    """The latest scheduled BetOnline read time at or before ``now``."""
    local = now.astimezone(PACIFIC)
    slots = [
        datetime.combine(local.date() - timedelta(days=days), at, PACIFIC)
        for days in (0, 1)
        for at in BETONLINE_TIMES
    ]
    return max(slot for slot in slots if slot <= local).astimezone(UTC)


class DecisionBot:
    def __init__(
        self,
        config: Config,
        store: DecisionStore,
        *,
        transcriber: WhisperTranscriber,
        claude: ClaudeClient,
        lines: SheetLines,
        espn: EspnClient,
        odds: OddsClient | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transcriber = transcriber
        self.claude = claude
        self.lines = lines
        self.espn = espn
        self._processing = asyncio.Lock()
        self._sync = asyncio.Lock()
        self._learning_retry_at: datetime | None = None
        self.baits = BaitStore(store)
        self.pickers = PickerFeed(config.picker_picks_path)
        self._bot: Any = None
        self._bait_checks = asyncio.Lock()
        self.odds = odds
        self.books = BookStore(store)
        self.guesses = GuessStore(store)
        self.picker_records = PickerRecords(store)
        self.outbox = Outbox(store)
        self.send_gap = SEND_GAP
        self._guesses_backfilled = False
        self._books_scheduled_at: datetime | None = None
        self._new_bait_at: datetime | None = None
        self._betonline: tuple[datetime, list[MarketEvent]] | None = None
        self._betonline_retry_at: datetime | None = None
        self._betonline_wait: timedelta | None = None
        self.quiet_hours = True  # tests turn this off to ignore the clock

    def authorized(self, handler: Handler) -> Handler:
        async def wrapped(
            update: Update,
            context: ContextTypes.DEFAULT_TYPE,
        ) -> None:
            user = update.effective_user
            chat = update.effective_chat
            if (
                user is None
                or chat is None
                or chat.type != ChatType.PRIVATE
                or user.id != self.config.allowed_user_id
            ):
                log.warning(
                    "Rejected update user=%s chat=%s",
                    user.id if user else None,
                    chat.type if chat else None,
                )
                return
            await handler(update, context)

        return wrapped

    async def post_init(self, application: Application) -> None:
        self.store.initialize()
        self.baits.initialize()
        self.books.initialize()
        self.guesses.initialize()
        self.picker_records.initialize()
        self.outbox.initialize()
        self.config.audio_dir.mkdir(parents=True, exist_ok=True)
        identity = await application.bot.get_me()
        if identity.username != self.config.expected_username:
            raise RuntimeError(
                "Decision helper identity mismatch: expected "
                f"@{self.config.expected_username}, got @{identity.username}"
            )
        await application.bot.set_my_commands(
            [
                BotCommand("games", "Today's and tomorrow's games; get my take"),
                BotCommand("recent", "Show the latest picks and leans"),
                BotCommand("stats", "Decision-quality report"),
                BotCommand("learnings", "Learnings from a day of decisions"),
                BotCommand("reparse", "Re-run parsing on the latest (or replied-to) note"),
                BotCommand("void", "Remove a mis-parsed open pick"),
                BotCommand("bait", "Today's NBA lines; mark the tempting side"),
                BotCommand("baitstats", "Which kinds of bait win and lose"),
                BotCommand("help", "How Bell works"),
            ]
        )
        assert application.job_queue is not None
        application.job_queue.run_repeating(
            self.sync_job,
            interval=self.config.sync_interval_seconds,
            first=30,
            name="decision-sync",
        )
        # Separate from decision-sync, whose Claude reviews can run long.
        self._bot = application.bot
        application.job_queue.run_repeating(
            self.bait_check_job, interval=60, first=20, name="bait-checks"
        )
        # Load Whisper before the first voice note so it is not slow.
        application.create_task(asyncio.to_thread(self.transcriber.warm))

    async def post_shutdown(self, application: Application) -> None:
        del application
        await self.lines.close()
        await self.espn.close()
        if self.odds is not None:
            await self.odds.close()

    async def start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        await update.message.reply_text("👋 " + HELP_TEXT)

    async def help(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        await update.message.reply_text(HELP_TEXT)

    async def receive_audio(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.message
        detected = telegram_audio(message)
        if detected is None:
            await message.reply_text("Send a voice note or an audio file.")
            return
        media, kind, suffix = detected
        if (
            media.file_size is not None
            and media.file_size > self.config.max_download_bytes
        ):
            await message.reply_text(
                "That audio is larger than Telegram's 20 MB bot download "
                "limit. Split it into shorter voice notes."
            )
            return
        if self._replied_bait(message) is not None:
            context.application.create_task(
                self._bait_voice_reason(message, media, suffix)
            )
            return
        entry, created = self.store.create_entry(
            telegram_chat_id=update.effective_chat.id,
            telegram_message_id=message.message_id,
            audio_kind=kind,
            status="awaiting_choice",
            audio_suffix=suffix,
        )
        if not created:
            return
        audio_path = self.audio_path(entry)
        try:
            telegram_file = await media.get_file()
            await telegram_file.download_to_drive(custom_path=audio_path)
            if audio_path.stat().st_size > self.config.max_download_bytes:
                raise RuntimeError("Downloaded audio exceeds 20 MB")
        except Exception as error:
            log.exception("Download failed for entry %s", entry["id"])
            audio_path.unlink(missing_ok=True)
            detail = str(error) or type(error).__name__
            self.store.fail_entry(entry["id"], detail[:1000])
            await message.reply_text(f"⚠️ I couldn't download that audio: {detail[:500]}")
            return
        await message.reply_text(
            "🎧 Got it. Parse this note or trash the audio?",
            reply_markup=choice_keyboard(entry["id"]),
        )

    def audio_path(self, entry: dict[str, Any]) -> Path:
        return self.config.audio_dir / f"{entry['id']}{entry['audio_suffix']}"

    async def choose(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        action, _, entry_id = str(query.data).partition(":")
        await query.answer()
        entry = self.store.choose(entry_id, action)
        if entry is None:
            await query.edit_message_text("This note was already handled.")
            return
        audio_path = self.audio_path(entry)
        if action == "trash":
            audio_path.unlink(missing_ok=True)
            await query.edit_message_text("🗑 Trashed. The audio was deleted.")
            return
        await query.edit_message_text(
            "🧾 Transcribing and parsing your end-of-day summary…"
            if action == "summary"
            else "🧠 Transcribing and parsing…"
        )
        context.application.create_task(
            self._process(entry_id, query.message, audio_path=audio_path)
        )

    async def omitted_bet(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        query = update.callback_query
        await query.answer()
        action, _, pick_id = str(query.data).partition(":")
        if action == "keepbet":
            pick = self.store.get_pick(pick_id)
            if pick is None:
                await query.edit_message_text("That bet no longer exists.")
                return
            await query.edit_message_text(f"✅ Kept as a bet:\n{describe_pick(pick)}")
            return
        try:
            pick = self.store.make_lean(pick_id)
        except LookupError as error:
            await query.edit_message_text(str(error))
            return
        await query.edit_message_text(f"↩️ Changed to a lean:\n{describe_pick(pick)}")

    async def remove(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        query = update.callback_query
        await query.answer()
        entry_id = str(query.data).partition(":")[2]
        try:
            picks = self.store.remove_entry(entry_id)
        except ValueError as error:
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(str(error))
            return
        self.audio_path(self.store.get_entry(entry_id)).unlink(missing_ok=True)
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text(
            f"🗑 Removed that note and its {len(picks)} pick(s)/lean(s). "
            "Send it again with what you meant."
        )

    async def reparse(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        replied = update.message.reply_to_message
        if replied is not None:
            target = self.store.entry_for_message(
                update.effective_chat.id, replied.message_id
            )
            if target is None:
                await update.message.reply_text(
                    "Reply /reparse to one of your own voice or text notes."
                )
                return
        else:
            target = self.store.latest_entry()
            if target is None:
                await update.message.reply_text("There is no saved note to reparse.")
                return
        await self._reparse(target["id"], update.message, context)

    async def reparse_button(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        await query.answer()
        await self._reparse(
            str(query.data).partition(":")[2], query.message, context
        )

    async def _reparse(
        self, entry_id: str, message: Any, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        try:
            entry = self.store.reopen_entry(entry_id)
        except (LookupError, ValueError) as error:
            await message.reply_text(str(error))
            return
        await message.reply_text("🔁 Reparsing that note…")
        context.application.create_task(
            self._process(entry["id"], message, text=entry["transcript"])
        )

    async def receive_text(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.message
        if await self._bait_reason(message, message.text or ""):
            return
        summary = bool(SUMMARY_TEXT.match(message.text or ""))
        entry, created = self.store.create_entry(
            telegram_chat_id=update.effective_chat.id,
            telegram_message_id=message.message_id,
            audio_kind="text",
            mode="summary" if summary else "note",
        )
        if not created:
            return
        await message.reply_text(
            "🧾 Parsing your end-of-day summary…" if summary else "📝 Parsing…"
        )
        context.application.create_task(
            self._process(entry["id"], message, text=message.text)
        )

    async def _process(
        self,
        entry_id: str,
        message: Any,
        *,
        audio_path: Path | None = None,
        text: str | None = None,
    ) -> None:
        async with self._processing:
            try:
                if text is None:
                    transcript = await asyncio.to_thread(
                        self.transcriber.transcribe, audio_path
                    )
                    # Keep the words even if parsing fails, so /reparse works.
                    self.store.set_transcript(entry_id, transcript)
                else:
                    transcript = text
                # A spoken "End of day summary…" is a summary even if the
                # plain Parse button was tapped.
                if SUMMARY_TEXT.match(transcript):
                    self.store.mark_summary(entry_id)
                recorded_at = parse_timestamp(
                    self.store.get_entry(entry_id)["created_at"]
                )
                entry = self.store.get_entry(entry_id)
                clarification = entry["clarification"]
                summary = entry["mode"] == "summary"
                # Reparsed or late-parsed notes use the lines from when they
                # were recorded, not today's.
                historic = utc_now() - recorded_at > HISTORIC_LINES_AFTER
                events = await self.candidate_events(
                    lines_as_of=recorded_at if historic else None
                )
                if not events:
                    raise RuntimeError(
                        "No recent or upcoming NFL or NBA games were "
                        "available to match your picks"
                    )
                parse = self.claude.summary if summary else self.claude.extract
                extraction = await parse(
                    transcript,
                    events,
                    recorded_at=recorded_at,
                    prior_views=self.store.prior_views(events, before=recorded_at),
                    clarification=clarification,
                )
                picks = self.store.save_extraction(
                    entry_id=entry_id,
                    transcript=transcript,
                    extraction=extraction,
                    events=events,
                    logged_at=recorded_at,
                    refresh_market=historic,
                )
                reply = format_saved(
                    picks,
                    self.store.entry_notes(entry_id),
                    transcript,
                    self.store.entry_passes(entry_id),
                    flag_missing=not summary,
                )
                if summary:
                    day = extraction.summary_day or max(
                        (eastern_day(pick["commence_time"]) for pick in picks),
                        default=(recorded_at - SUMMARY_DAY_ROLLOVER)
                        .astimezone(EASTERN)
                        .date()
                        .isoformat(),
                    )
                    reply = f"🧾 End-of-day summary for {day}\n\n{reply}"
                await message.reply_text(
                    reply, reply_markup=remove_keyboard(entry_id)
                )
                if summary:
                    for pick in self.store.omitted_bets(entry_id, day):
                        await message.reply_text(
                            "❓ Your end-of-day summary didn't mention this "
                            f"bet:\n{describe_pick(pick)}\nIs it still a bet?",
                            reply_markup=omitted_keyboard(pick["id"]),
                        )
            except Exception as error:
                log.exception("Entry %s failed", entry_id)
                detail = str(error) or type(error).__name__
                self.store.fail_entry(entry_id, detail[:1000])
                await message.reply_text(
                    f"⚠️ I couldn't save that one: {detail[:500]}"
                )

    async def candidate_events(
        self,
        lines_as_of: datetime | None = None,
        day_offsets: range | None = None,
        sports: tuple[str, ...] = ("nfl", "nba"),
        sheet_only_on_failure: bool = False,
    ) -> list[MarketEvent]:
        """ESPN games from the last few days through the next week, with
        BetOnline lines from the forwarder's sheet (no paid API calls).

        ``lines_as_of`` swaps in the lines BetOnline showed at that time, and
        centers the window on it (a reparsed older note).
        ``day_offsets`` limits the ESPN days (ET, relative to today).
        ``sports`` limits the leagues. ``sheet_only_on_failure`` adds games
        that only the lines sheet has just for dates ESPN failed to return
        (the bait features; otherwise a game ESPN lists later gets a second id).
        """
        now = lines_as_of or utc_now()
        today = now.astimezone(EASTERN).date()
        offsets = day_offsets or range(
            1 - STARTED_LOOKBACK_DAYS, CANDIDATE_WINDOW.days + 1
        )
        dates = [
            (today + timedelta(days=offset)).strftime("%Y%m%d")
            for offset in offsets
        ]
        events: list[MarketEvent] = []
        failures: list[str] = []
        for sport in sports:
            try:
                sheet = await self.lines.fetch(sport, as_of=lines_as_of)
            except Exception as error:
                log.warning("Lines sheet read failed for %s: %s", sport, error)
                failures.append(f"{sport.upper()} lines: {error}")
                sheet = []
            results = await asyncio.gather(
                *(self.espn.fetch_events(sport, date) for date in dates),
                return_exceptions=True,
            )
            games: dict[str, MarketEvent] = {}
            failed_dates: set[str] = set()
            for date, result in zip(dates, results):
                if isinstance(result, BaseException):
                    log.warning("ESPN fetch failed for %s %s: %s", sport, date, result)
                    failures.append(f"{sport.upper()} {date}: {result}")
                    failed_dates.add(date)
                    continue
                for game in result:
                    if parse_timestamp(game.commence_time) <= now + CANDIDATE_WINDOW:
                        games[game.id] = game
            matched: set[str] = set()
            for game in games.values():
                line = match_event(
                    sheet,
                    event_id="",
                    away_team=game.away_team,
                    home_team=game.home_team,
                    commence_time=game.commence_time,
                )
                if line is not None:
                    matched.add(line.id)
                # A sheet row means Bovada has posted the game; with no
                # lines in it now, Bovada pulled it (off the board).
                events.append(
                    replace(with_lines(game, line), book="Bovada")
                    if line is not None
                    else game
                )
            # Sheet games ESPN didn't return (an ESPN outage) stay pickable.
            events.extend(
                replace(line, book="Bovada")
                for line in sheet
                if line.id not in matched
                and now < parse_timestamp(line.commence_time) <= now + CANDIDATE_WINDOW
                and (
                    not sheet_only_on_failure
                    or parse_timestamp(line.commence_time).astimezone(EASTERN).strftime("%Y%m%d")
                    in failed_dates
                )
            )
        if not events and failures:
            raise RuntimeError("Game data unavailable (" + "; ".join(failures[:4]) + ")")
        return sorted(events, key=lambda event: event.commence_time)

    async def sync_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if self._sync.locked():
            return
        async with self._sync:
            for step in (
                self.sync_markets,
                self.sync_results,
                self.sync_reviews,
                self.sync_learnings,
                self.sync_baits,
                self.sync_book_results,
                self.sync_picker_grades,
            ):
                try:
                    await step()
                except Exception:
                    log.exception("%s failed", step.__name__)

    async def sync_markets(self) -> None:
        due = self.store.due_market_picks()
        for sport in sorted({pick["sport"] for pick in due}):
            events = await self.lines.fetch(sport)
            for pick in (item for item in due if item["sport"] == sport):
                event = match_event(
                    events,
                    event_id=pick["event_id"],
                    away_team=pick["away_team"],
                    home_team=pick["home_team"],
                    commence_time=pick["commence_time"],
                )
                self.store.record_market_snapshot(pick["id"], event)

    async def sync_results(self) -> None:
        due = self.store.due_result_picks()
        cache: dict[tuple[str, str], list[Any]] = {}
        for pick in due:
            date = (
                parse_timestamp(pick["commence_time"])
                .astimezone(EASTERN)
                .strftime("%Y%m%d")
            )
            key = (pick["sport"], date)
            if key not in cache:
                cache[key] = await self.espn.fetch_finals(*key)
            game = match_final(
                cache[key],
                away_team=pick["away_team"],
                home_team=pick["home_team"],
                commence_time=pick["commence_time"],
            )
            if game is None:
                self.store.defer_result(pick["id"])
            else:
                self.store.settle_pick(pick["id"], game)

    async def sync_reviews(self) -> None:
        """Grade each final decision's process. Reviews are stored for
        /stats and opinions, not sent."""
        for pick in self.store.due_analysis():
            record = {
                key: pick[key]
                for key in (
                    "sport",
                    "away_team",
                    "home_team",
                    "pick_type",
                    "selection",
                    "line",
                    "line_source",
                    "price_at_pick",
                    "spread_team",
                    "spread_at_pick",
                    "my_line_low",
                    "my_line_high",
                    "expected_line",
                    "expected_line_words",
                    "confidence_probability",
                    "confidence_label",
                    "reasoning",
                    "commitment",
                    "logged_after_start",
                    "result",
                    "away_score",
                    "home_score",
                    "closing_line",
                    "closing_price",
                    "closing_value",
                )
            }
            path = self.store.decision_path(pick["id"])
            record["path"] = [
                {
                    "pick_type": step["pick_type"],
                    "selection": step["selection"],
                    "line": step["line"],
                    "commitment": step["commitment"],
                    "logged_at": step["created_at"],
                    "reasoning": step["reasoning"],
                    "result_if_kept": step["result"],
                }
                for step in path
            ]
            record["logged_at"] = pick["created_at"]
            record["number_edge"] = pick_edge(pick)
            record["line_vs_expected"] = pick_expected_gap(pick)
            record["from_end_of_day_summary"] = pick.get("entry_mode") == "summary"
            record["commence_time"] = pick["commence_time"]
            record["uncertainties"] = json.loads(pick["uncertainties_json"])
            game = self.store.game_record(
                pick["sport"],
                pick["away_team"],
                pick["home_team"],
                pick["commence_time"],
            )
            record["all_notes_on_game"] = game["notes"] or [
                {"logged_at": pick["created_at"], "transcript": pick["transcript"]}
            ]
            record["game_notes"] = game["game_notes"]
            record["recent_daily_rules"] = [
                {"day": item["day"], "rules_to_try": item["rules_to_try"]}
                for item in self.store.recent_learnings(
                    3, before_day=eastern_day(pick["commence_time"])
                )
            ]
            try:
                review = await self.claude.review(record)
            except Exception as error:
                log.warning("Review failed for %s: %s", pick["id"], error)
                self.store.defer_analysis(pick["id"])
                continue
            self.store.complete_analysis(pick["id"], review)

    def _today_and_tomorrow(
        self, events: list[MarketEvent]
    ) -> list[MarketEvent]:
        today = utc_now().astimezone(EASTERN).date()
        days = {today, today + timedelta(days=1)}
        return [
            event
            for event in events
            if parse_timestamp(event.commence_time).astimezone(EASTERN).date()
            in days
        ]

    async def games(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        try:
            events = self._today_and_tomorrow(
                await self.candidate_events(day_offsets=range(0, 2))
            )
        except Exception as error:
            log.exception("Games list failed")
            await update.message.reply_text(f"⚠️ Couldn't load games: {error}")
            return
        if not events:
            await update.message.reply_text(
                "No NFL or NBA games today or tomorrow."
            )
            return
        await update.message.reply_text(
            format_games(events, utc_now()),
            reply_markup=games_keyboard(events),
        )

    async def choose_game(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        await query.answer()
        _, sport, event_id = str(query.data).split(":", 2)
        context.application.create_task(
            self._opinion(sport, event_id, query.message)
        )

    async def _opinion(self, sport: str, event_id: str, message: Any) -> None:
        try:
            events = await self.candidate_events(day_offsets=range(0, 2))
            event = next(
                (
                    item
                    for item in events
                    if item.sport == sport and item.id.startswith(event_id)
                ),
                None,
            )
            if event is None:
                await message.reply_text(
                    "That game is no longer in today's or tomorrow's list."
                )
                return
            thinking = await message.reply_text(
                f"🤔 Thinking about {event.away_team} @ {event.home_team}…"
            )
            opinion = await self.claude.opinion(
                await self.opinion_context(event)
            )
            await thinking.edit_text(format_opinion(event, opinion))
        except Exception as error:
            log.exception("Opinion failed for %s %s", sport, event_id)
            detail = str(error) or type(error).__name__
            await message.reply_text(f"⚠️ I couldn't form an opinion: {detail[:500]}")

    async def opinion_context(self, event: MarketEvent) -> dict[str, Any]:
        game = event.prompt_dict()
        game["already_started"] = parse_timestamp(event.commence_time) <= utc_now()
        try:
            opening = match_event(
                await self.lines.fetch_opening(event.sport),
                event_id="",
                away_team=event.away_team,
                home_team=event.home_team,
                commence_time=event.commence_time,
            )
        except Exception as error:
            log.warning("Opening lines unavailable: %s", error)
            opening = None
        if opening is not None:
            game["betonline_opening_lines"] = with_lines(
                replace(event, markets={}), opening
            ).prompt_dict()["betonline_lines"]
        return {
            "game": game,
            "my_views": self.store.game_record(
                event.sport, event.away_team, event.home_team, event.commence_time
            ),
            "track_record": {
                "all_decisions": self.store.stats(None),
                "bets": self.store.stats("pick"),
                "side_changes": self.store.flip_stats(),
                "recent_lessons": self.store.recent_lessons(),
                "daily_learnings": [
                    {
                        key: item[key]
                        for key in ("day", "summary", "did_not_work", "rules_to_try")
                    }
                    | {"picker_signals": item.get("picker_signals", "")}
                    for item in self.store.recent_learnings(3)
                ],
            },
        }

    def due_learning_day(self, now: datetime | None = None) -> str | None:
        """The oldest Eastern day with thoughts but no learnings, once it is
        past 9 ET the next morning and every pick is graded and reviewed (or
        a day later, if no review is still retrying). Days run oldest first."""
        current = (now or utc_now()).astimezone(EASTERN)
        done = self.store.learning_days()
        days: dict[str, list[dict[str, Any]]] = {}
        for row in self.store.discussed_games():
            days.setdefault(eastern_day(row["commence_time"]), []).append(row)
        for day in sorted(days):
            if day in done:
                continue
            ready_at = datetime.combine(
                date.fromisoformat(day) + timedelta(days=1),
                time(LEARNING_HOUR),
                EASTERN,
            )
            if current < ready_at:
                return None
            settled = all(
                row["status"] == "final" and row["analysis_status"] != "pending"
                for row in days[day]
            )
            reviewing = any(
                row["analysis_status"] == "pending"
                and row["analysis_attempts"] < LEARNING_REVIEW_ATTEMPTS
                for row in days[day]
            )
            overdue = current >= ready_at + timedelta(days=1) and not reviewing
            return day if settled or overdue else None
        return None

    async def sync_learnings(self) -> None:
        """Write one day's learnings per tick, so past days backfill in order.
        Stored for /learnings, opinions, and reviews; never sent."""
        now = utc_now()
        if self._learning_retry_at is not None and now < self._learning_retry_at:
            return
        day = self.due_learning_day(now)
        if day is None:
            return
        try:
            learning = await self.claude.learnings(await self.learning_context(day))
        except Exception:
            self._learning_retry_at = now + LEARNING_RETRY
            raise
        self._learning_retry_at = None
        self.store.save_learning(day, learning.as_dict())
        log.info("Saved daily learnings for %s", day)

    async def learning_context(self, day: str) -> dict[str, Any]:
        starts: dict[tuple[str, str, str], str] = {}
        for row in self.store.discussed_games():
            if eastern_day(row["commence_time"]) == day:
                starts.setdefault(
                    (row["sport"], row["away_team"], row["home_team"]),
                    row["commence_time"],
                )
        finals: dict[str, list[FinalGame]] = {}
        for sport in sorted({key[0] for key in starts}):
            try:
                finals[sport] = await self.espn.fetch_finals(
                    sport, day.replace("-", "")
                )
            except Exception as error:
                log.warning("Finals unavailable for %s %s: %s", sport, day, error)
                finals[sport] = []
        games = []
        transcripts: dict[tuple[str, str], dict[str, str]] = {}
        record = {"all": [0, 0, 0], "bets": [0, 0, 0]}
        for (sport, away, home), start in sorted(starts.items(), key=lambda item: item[1]):
            game = self.store.game_record(sport, away, home, start, detailed=True)
            # One note often covers several games; list each transcript once.
            for note in game.pop("notes"):
                transcripts.setdefault((note["logged_at"], note["transcript"]), note)
            final = match_final(
                finals[sport], away_team=away, home_team=home, commence_time=start
            )
            for decision in game["decisions"]:
                decision["actual"] = actual_outcome(decision, home, final)
                if decision["role"] == "final":
                    buckets = [record["all"]]
                    if decision["commitment"] == "pick":
                        buckets.append(record["bets"])
                    for bucket in buckets:
                        for index, result in enumerate(("win", "loss", "push")):
                            bucket[index] += decision["result"] == result
            games.append(
                {
                    "sport": sport,
                    "game": f"{away} @ {home}",
                    "start": start,
                    "final_score": (
                        {away: final.away_score, home: final.home_score}
                        if final is not None
                        else None
                    ),
                    **game,
                }
            )
        return {
            "day": day,
            "games": games,
            "transcripts": sorted(
                transcripts.values(), key=lambda note: note["logged_at"]
            ),
            "day_record": {
                name: "{}-{}-{}".format(*counts) for name, counts in record.items()
            },
            "prior_days": self.store.recent_learnings(7, before_day=day),
            "track_record": {
                "all_decisions": self.store.stats(None),
                "bets": self.store.stats("pick"),
                "side_changes": self.store.flip_stats(),
            },
        }

    async def learnings(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        day = context.args[0] if context.args else None
        if day is not None:
            try:
                day = date.fromisoformat(day).isoformat()
            except ValueError:
                await update.message.reply_text("Usage: /learnings [YYYY-MM-DD]")
                return
        learning = self.store.learning(day)
        if learning is None:
            await update.message.reply_text(
                f"No learnings for {day} yet."
                if day
                else "No daily learnings yet; the first comes the morning "
                "after a day with notes."
            )
            return
        await update.message.reply_text(format_learning(learning))

    async def recent(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        picks = self.store.recent()
        if not picks:
            await update.message.reply_text("No picks saved yet.")
            return
        lines = []
        for pick in picks:
            status = (
                str(pick["result"]).upper()
                if pick["status"] == "final"
                else pick["status"]
            )
            lines.append(f"[{status}] {describe_pick(pick)}")
        await update.message.reply_text("\n".join(lines))

    async def stats(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        await update.message.reply_text(
            format_stats(
                self.store.stats(None),
                self.store.stats("pick"),
                self.store.flip_stats(),
            )
        )

    async def void(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not context.args:
            await update.message.reply_text("Usage: /void <id-prefix>")
            return
        try:
            pick = self.store.void(context.args[0])
        except (LookupError, ValueError) as error:
            await update.message.reply_text(str(error))
            return
        await update.message.reply_text(f"Voided {describe_pick(pick)}")

    # --- Bait tracker ----------------------------------------------------

    async def bait_events(self) -> list[MarketEvent]:
        """The NBA games to bait: today's and the next two days' (ET), so
        lines the books post two days out are offered too. Some may have no
        line yet."""
        today = utc_now().astimezone(EASTERN).date()
        days = {today + timedelta(days=offset) for offset in range(BAIT_DAYS)}
        return [
            event
            for event in await self._with_betonline(
                await self.candidate_events(
                    day_offsets=range(0, BAIT_DAYS), sports=("nba",), sheet_only_on_failure=True
                )
            )
            if parse_timestamp(event.commence_time).astimezone(EASTERN).date() in days
        ]

    async def _notify(
        self,
        text: str,
        reply_markup: Any = None,
        *,
        commence_time: str,
        key: str | None = None,
        kind: str = "",
        ref: str | None = None,
    ) -> None:
        """Queue an unprompted bait message (see ``outbox``). The bait job
        sends after each tick's checks, so a batch is ordered by tip-off: one
        at a time, ``send_gap`` apart, earliest tip-off first; a newer one
        with the same ``key`` replaces an unsent one."""
        self.outbox.add(
            text,
            reply_markup.to_dict() if reply_markup is not None else None,
            commence_time=commence_time,
            now=utc_now(),
            key=key,
            kind=kind,
            ref=ref,
        )
        if not self.send_gap:
            await self.dispatch_outbox()  # unpaced (tests): send at once

    async def dispatch_outbox(self) -> None:
        """Send the next queued message if the gap since the last allows.
        It is marked sent first and never retried: Telegram can deliver a
        message and still time out the reply (2026-11-17: one alert arrived
        six times)."""
        item = self.outbox.take_next(utc_now(), self.send_gap)
        if item is None:
            return
        markup = (
            InlineKeyboardMarkup.de_json(item["markup"], None) if item["markup"] else None
        )
        try:
            message = await self._bot.send_message(
                self.config.allowed_user_id, item["text"], reply_markup=markup
            )
        except TelegramError as error:
            log.warning("Bait message may not have been delivered: %s", error)
            return
        message_id = getattr(message, "message_id", None)
        if item["kind"] == "guess" and item["ref"] and isinstance(message_id, int):
            self.guesses.link_message(item["ref"], message_id)

    def _quiet(self, now: datetime) -> bool:
        return self.quiet_hours and in_quiet_hours(now)

    @property
    def _betonline_path(self) -> Path:
        return self.config.state_dir / "betonline-fallback.json"

    def _load_betonline(self) -> tuple[datetime, list[MarketEvent]] | None:
        """The last scheduled read survives restarts."""
        try:
            saved = json.loads(self._betonline_path.read_text(encoding="utf-8"))
            return parse_timestamp(saved["fetched_at"]), parse_betonline(saved["payload"])
        except (OSError, KeyError, TypeError, ValueError):
            return None

    async def refresh_betonline(self) -> None:
        """Read BetOnline at midnight, 3 PM and 8 PM Pacific (once per slot, or
        right away if the latest slot was missed)."""
        if self.odds is None:
            return
        now = utc_now()
        if self._betonline is None:
            self._betonline = self._load_betonline()
        if self._betonline is not None and self._betonline[0] >= betonline_slot(now):
            return
        if self._betonline_retry_at is not None and now < self._betonline_retry_at:
            return
        try:
            payload = await self.odds.fetch_betonline(now, now + timedelta(days=BAIT_DAYS))
        except ODDS_READ_ERRORS as error:
            self._betonline_wait = (
                min(self._betonline_wait * 2, BETONLINE_RETRY_MAX)
                if self._betonline_wait
                else BETONLINE_RETRY_FIRST
            )
            self._betonline_retry_at = now + self._betonline_wait
            log.warning(
                "BetOnline fallback read failed (%s); next try in %d minutes",
                describe_odds_error(error),
                self._betonline_wait.total_seconds() // 60,
            )
            return
        self._betonline_retry_at = self._betonline_wait = None
        self._betonline_path.write_text(
            json.dumps({"fetched_at": timestamp(now), "payload": payload}),
            encoding="utf-8",
        )
        self._betonline = (now, parse_betonline(payload))

    async def _with_betonline(self, events: list[MarketEvent]) -> list[MarketEvent]:
        """Upcoming NBA games Bovada hasn't posted get BetOnline's line from
        the last scheduled read, marked as BetOnline, until Bovada has one.
        Games Bovada pulled stay off the board."""
        now = utc_now()
        missing = {
            event.id
            for event in events
            if event.sport == "nba"
            and not has_line(event)
            # Only games Bovada hasn't posted; a pulled game stays off the
            # board rather than showing BetOnline's older number.
            and not event.book
            and parse_timestamp(event.commence_time) > now
        }
        if self.odds is None:
            return events  # Bovada only: no key, so no BetOnline (not even a saved read)
        if self._betonline is None:
            self._betonline = self._load_betonline()
        if not missing or self._betonline is None:
            return events
        filled = []
        for event in events:
            if event.id in missing:
                line = match_event(
                    self._betonline[1],
                    event_id="",
                    away_team=event.away_team,
                    home_team=event.home_team,
                    commence_time=event.commence_time,
                )
                if line is not None:
                    event = replace(with_lines(event, line), book="BetOnline")
            filled.append(event)
        return filled

    async def _bait_event(self, event_id: str) -> MarketEvent | None:
        return next(
            (
                event
                for event in await self.bait_events()
                if event.id.startswith(event_id)
            ),
            None,
        )

    def _board(self, events: list[MarketEvent]) -> tuple[str, InlineKeyboardMarkup]:
        baited = self.baits.baited_events(event.id for event in events)
        revealed = self.baits.revealed_ids(event.id for event in events)
        now = utc_now()
        return (
            format_board(events, baited, now, EASTERN, revealed),
            board_keyboard(events, baited, now, revealed),
        )

    async def bait_board_show(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """👀 on /bait: reveal one game's line (or all, ``*``) for every
        view and redraw the board."""
        del context
        query = update.callback_query
        _, event_id = str(query.data).split(":", 1)
        try:
            events = await self.bait_events()
        except Exception as error:
            log.exception("Bait lines failed")
            await query.answer(f"Couldn't load NBA lines: {error}"[:200], show_alert=True)
            return
        now = utc_now()
        targets = [
            event
            for event in events
            if has_line(event)
            and parse_timestamp(event.commence_time) > now
            and (event_id == "*" or event.id.startswith(event_id))
        ]
        if not targets:
            await query.answer("That game has tipped off or is off the board.", show_alert=True)
            return
        await query.answer()
        for event in targets:
            self.baits.mark_revealed(event, now)
            self._watch_line(event, now)
        text, keyboard = self._board(events)
        try:
            await query.edit_message_text(text, reply_markup=keyboard)
        except BadRequest as error:
            log.info("Bait board not edited: %s", error)

    async def bait_board(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        try:
            events = await self.bait_events()
        except Exception as error:
            log.exception("Bait board failed")
            await update.message.reply_text(f"⚠️ Couldn't load NBA lines: {error}")
            return
        if not events:
            await update.message.reply_text("No NBA games left today or tomorrow.")
            return
        text, keyboard = self._board(events)
        await update.message.reply_text(text, reply_markup=keyboard)

    async def bait_take(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """A side tapped on the board (``bait``), again after a line check
        (``baitre``), or dropped (``baitpass``)."""
        del context
        query = update.callback_query
        source, side, line, event_id = str(query.data).split(":", 3)
        try:
            event = await self._bait_event(event_id)
        except Exception as error:
            log.exception("Bait lines failed")
            await query.answer(f"Couldn't load NBA lines: {error}"[:200], show_alert=True)
            return
        if event is None or parse_timestamp(event.commence_time) <= utc_now():
            await query.answer("That game has tipped off; bait closes at tip.", show_alert=True)
            return
        await query.answer()
        team = event.away_team if side[0] == "a" else event.home_team
        book = "BetOnline" if side.endswith("b") else "Bovada"
        # Record the number and book on the button you tapped; its price
        # only if that book still shows that number.
        number = decode_line(line)
        pick_type = "winner" if number is None else "spread"
        current_type, current_line, price = side_quote(event, team)
        if (current_type, current_line, book_of(event)) != (pick_type, number, book):
            price = None
        bait, created = self.baits.record(
            event,
            action="pass" if source == "baitpass" else "take",
            selection=team,
            pick_type=pick_type,
            line=number,
            price=price,
            book=book,
        )
        try:
            if source == "bait":
                text, keyboard = self._board(await self.bait_events())
                await query.edit_message_text(text, reply_markup=keyboard)
            else:
                await query.edit_message_reply_markup(
                    reply_markup=without_game(
                        getattr(query.message, "reply_markup", None), event.id
                    )
                )
        except BadRequest as error:  # unchanged message
            log.info("Bait message not edited: %s", error)
        if not created:
            await query.message.reply_text(
                "Already logged. Tap 🔄 Latest line on its confirmation to "
                "check for a move."
            )
            return
        sent = await query.message.reply_text(
            self._bait_text(
                bait,
                format_confirmation(bait, self.baits.game_history(event.id), EASTERN),
                remember=True,
            ),
            reply_markup=confirmation_keyboard(bait),
        )
        self.baits.link_message(sent.message_id, bait["id"])

    async def bait_latest(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        query = update.callback_query
        _, event_id = str(query.data).split(":", 1)
        try:
            event = await self._bait_event(event_id)
        except Exception as error:
            log.exception("Bait lines failed")
            await query.answer(f"Couldn't load NBA lines: {error}"[:200], show_alert=True)
            return
        if event is None or parse_timestamp(event.commence_time) <= utc_now():
            await query.answer("That game has tipped off; bait closes at tip.", show_alert=True)
            return
        history = self.baits.game_history(event.id)
        if not history:
            await query.answer("No bait on this game yet.", show_alert=True)
            return
        await query.answer()
        text, _ = format_latest(event, history, EASTERN)
        await query.message.reply_text(
            self._bait_text(history[-1], text, remember=True),
            reply_markup=latest_keyboard(event, history[-1]),
        )

    async def bait_tag(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        query = update.callback_query
        _, tag, bait_id = str(query.data).split(":", 2)
        try:
            bait = self.baits.toggle_tag(bait_id, tag)
        except (LookupError, ValueError) as error:
            await query.answer(str(error), show_alert=True)
            return
        await query.answer()
        await query.edit_message_text(
            self._bait_text(
                bait,
                format_confirmation(bait, self.baits.game_history(bait["event_id"]), EASTERN),
            ),
            reply_markup=confirmation_keyboard(bait),
        )

    async def bait_why(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        query = update.callback_query
        _, bait_id = str(query.data).split(":", 1)
        bait = self.baits.get(bait_id)
        if bait is None:
            await query.answer("Bait not found", show_alert=True)
            return
        await query.answer()
        prompt = await query.message.reply_text(
            f"✍️ Why does {describe_bait(bait)} look so tempting? Type it or "
            "send a voice note.",
            reply_markup=ForceReply(input_field_placeholder="Why it's tempting"),
        )
        self.baits.link_message(prompt.message_id, bait_id)

    async def bait_undo(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Delete a mis-tapped bait (only the game's latest, before tip) and
        offer the game's sides again at the current number."""
        del context
        query = update.callback_query
        _, bait_id = str(query.data).split(":", 1)
        bait = self.baits.get(bait_id)
        if bait is None:
            await query.answer("Already removed.", show_alert=True)
            return
        if parse_timestamp(bait["commence_time"]) <= utc_now():
            await query.answer("That game has tipped off; bait can't be undone.", show_alert=True)
            return
        removed = self.baits.delete_latest(bait_id)
        if removed is None:
            await query.answer(
                "Only your latest bait on this game can be undone.", show_alert=True
            )
            return
        await query.answer()
        await query.edit_message_text(
            f"↩️ Removed: {describe_bait(removed)} · "
            f"{removed['away_team']} @ {removed['home_team']}. Pick again below."
        )
        try:
            event = await self._bait_event(removed["event_id"])
        except Exception as error:
            log.exception("Bait lines failed")
            await query.message.reply_text(f"⚠️ Couldn't load NBA lines: {error}"[:500])
            return
        if event is None:
            await query.message.reply_text("That game is no longer on the board.")
            return
        history = self.baits.game_history(event.id)
        if history:
            text, _ = format_latest(event, history, EASTERN)
            await query.message.reply_text(
                text, reply_markup=latest_keyboard(event, history[-1])
            )
        elif has_line(event):
            await query.message.reply_text(
                f"🎣 {event.away_team} @ {event.home_team}: pick the tempting side.",
                reply_markup=InlineKeyboardMarkup([side_buttons(event, "baitre")]),
            )
        else:
            await query.message.reply_text(
                f"⏸ {event.away_team} @ {event.home_team} is off the board right now; "
                "use /bait once it's back."
            )

    def _replied_bait(self, message: Any) -> dict[str, Any] | None:
        reply_to = getattr(message, "reply_to_message", None)
        if reply_to is None:
            return None
        return self.baits.for_message(reply_to.message_id)

    async def _bait_reason(self, message: Any, text: str) -> bool:
        """A text reply to a bait confirmation or reason prompt is its
        reason, not a note to parse."""
        bait = self._replied_bait(message)
        if bait is None or not text.strip():
            return False
        bait = self.baits.add_reason(bait["id"], text)
        await self._confirm_reason(message, bait)
        return True

    async def _bait_voice_reason(self, message: Any, media: Any, suffix: str) -> None:
        bait = self._replied_bait(message)
        directory = self.config.state_dir / "bait-audio"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{bait['id']}-{message.message_id}{suffix}"
        try:
            telegram_file = await media.get_file()
            await telegram_file.download_to_drive(custom_path=path)
            async with self._processing:
                text = await asyncio.to_thread(self.transcriber.transcribe, path)
            if not text.strip():
                raise RuntimeError("I couldn't hear any words")
            bait = self.baits.add_reason(bait["id"], text)
            await self._confirm_reason(message, bait)
        except Exception as error:
            log.exception("Bait voice reason failed")
            detail = str(error) or type(error).__name__
            await message.reply_text(f"⚠️ I couldn't save that reason: {detail[:300]}")
        finally:
            path.unlink(missing_ok=True)

    async def _confirm_reason(self, message: Any, bait: dict[str, Any]) -> None:
        await message.reply_text(
            f"📝 Reason saved for {describe_bait(bait)}: "
            f"{bait['reason'].replace(chr(10), ' · ')}"[:TELEGRAM_LIMIT]
        )

    async def bait_stats(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        del context
        baits = self.baits.all()
        text = "\n".join(
            [
                format_bait_stats(baits, EASTERN, self.pickers),
                *format_book_stats(self.books.all(), baits),
                *format_guess_stats(self.guesses.all()),
            ]
        )
        await update.message.reply_text(text[:TELEGRAM_LIMIT])

    async def bait_check_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        if self._bait_checks.locked():
            return
        async with self._bait_checks:
            try:
                await self.send_morning_catchup()
            except Exception:
                log.exception("Bait morning catch-up failed")
            try:
                await self.check_baited_lines()
            except Exception:
                log.exception("Bait line checks failed")
            try:
                await self.check_picker_updates()
            except Exception:
                log.exception("Bait picker updates failed")
            try:
                await self.check_books()
            except Exception:
                log.exception("Book checks failed")
            try:
                await self.refresh_betonline()
            except Exception:
                log.exception("BetOnline fallback read failed")
            try:
                await self.announce_new_bait()
            except Exception:
                log.exception("New bait announcement failed")
            try:
                await self.check_line_guesses()
            except Exception:
                log.exception("Spread change guesses failed")
            try:
                await self.dispatch_outbox()
            except Exception:
                log.exception("Bait outbox failed")

    def _watch_line(self, event: MarketEvent, now: datetime, seen_at: datetime | None = None) -> None:
        """Watch a revealed, unbaited game's spread from the number seen."""
        side = reference_side(event)
        if side is None or self.baits.game_history(event.id):
            return
        self.guesses.watch(event, side[0], side[1], seen_at or now, now)

    async def _backfill_line_watches(self, events: dict[str, MarketEvent], now: datetime) -> None:
        """Games revealed before this feature: the number seen is Bovada's
        line at the reveal, from the line snapshots."""
        watched = self.guesses.watched()
        for row in self.baits.revealed_open(now):
            event = events.get(row["event_id"])
            if event is None or event.id in watched:
                continue
            revealed_at = parse_timestamp(row["revealed_at"])
            try:
                then = await self.lines.fetch("nba", as_of=revealed_at)
            except Exception as error:
                log.warning("Line snapshot read failed: %s", error)
                return
            line = match_event(
                then,
                event_id="",
                away_team=event.away_team,
                home_team=event.home_team,
                commence_time=event.commence_time,
            )
            if line is not None:
                self._watch_line(with_lines(event, line), now, seen_at=revealed_at)

    async def check_line_guesses(self) -> None:
        """Revealed games you didn't bait: when the spread moves from the
        last number you saw, ask which way before showing it; 30 minutes
        before tip, a last chance to bait games you guessed on."""
        now = utc_now()
        due = self.guesses.due(now)
        if not due and self._guesses_backfilled:
            return
        events = {event.id: event for event in await self.bait_events()}
        if not self._guesses_backfilled:
            await self._backfill_line_watches(events, now)
            self._guesses_backfilled = True
            due = self.guesses.due(now)
        for watch in due:
            event_id = watch["event_id"]
            event = events.get(event_id)
            if self.baits.game_history(event_id) or (
                event is not None and parse_timestamp(event.commence_time) <= now
            ):
                self.guesses.stop(event_id)  # baited (bait alerts take over) or tipped
                continue
            if event is None:
                self.guesses.reschedule(event_id, now)
                continue
            if now >= parse_timestamp(event.commence_time) - LAST_CHANCE:
                answered = self.guesses.answered(event_id)
                self.guesses.mark_last_chance(event_id, now)
                if answered and has_line(event) and not self._quiet(now):
                    await self._notify(
                        format_last_chance(watch, answered, event, EASTERN),
                        InlineKeyboardMarkup([side_buttons(event, "baitre")]),
                        commence_time=event.commence_time,
                        key=f"last:{event_id}",
                    )
                continue
            current = spread_for(event, watch["team"])
            if (
                self._quiet(now)
                or current is None
                or abs(current - watch["seen_line"]) < GUESS_MOVE
            ):
                self.guesses.reschedule(event_id, now)
                continue
            row, replaced = self.guesses.open_guess(watch, current, now)
            self.guesses.reschedule(event_id, now)
            await self._retire_questions(replaced)
            await self._notify(
                format_question(row, EASTERN),
                question_keyboard(row),
                commence_time=row["commence_time"],
                key=f"guess:{event_id}",
                kind="guess",
                ref=row["id"],
            )

    async def _retire_questions(self, replaced: list[dict[str, Any]]) -> None:
        """Point sent, unanswered questions at the newer one."""
        for old in replaced:
            if old["telegram_message_id"]:
                try:
                    await self._bot.edit_message_text(
                        "🔮 That line moved again; answer the newer question below.",
                        chat_id=self.config.allowed_user_id,
                        message_id=old["telegram_message_id"],
                    )
                except TelegramError as error:
                    log.info("Old guess not edited: %s", error)

    async def guess_answer(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """🔼/🔽 on a spread-change question: grade it, show the move, and
        offer the sides at the current number."""
        del context
        query = update.callback_query
        _, guess_id, code = str(query.data).split(":", 2)
        now = utc_now()
        row = self.guesses.answer(guess_id, "toward" if code == "t" else "away", now)
        if row is None:
            existing = self.guesses.get(guess_id)
            if existing is None or existing["status"] != "answered":
                await self._ack(
                    query,
                    "The line moved again; answer the newer 🔮 question.",
                    show_alert=True,
                )
                return
            # Answered already, but the message may still show the buttons
            # (a failed edit): show the result again instead.
            row = existing
        await self._ack(query)
        try:
            event = await self._bait_event(row["event_id"])
        except Exception as error:
            log.warning("Bait lines failed: %s", error)
            event = None
        now_line = spread_for(event, row["team"]) if event is not None else None
        if row.get("source") != "bait":
            self.guesses.saw(row["event_id"], row["new_line"] if now_line is None else now_line, now)
        await self._show_guess_result(query, row, event, now_line, now)

    @staticmethod
    async def _ack(query: Any, text: str | None = None, show_alert: bool = False) -> None:
        """Answer a button tap. The answer is already saved by then, so a
        Telegram hiccup here must not stop the message from updating."""
        try:
            await query.answer(text, show_alert=show_alert)
        except TelegramError as error:
            log.warning("Callback answer failed: %s", error)

    async def _show_guess_result(
        self, query: Any, row: dict[str, Any], event: MarketEvent | None,
        now_line: float | None, now: datetime,
    ) -> None:
        text = format_answer(row, now_line)
        rows = []
        history = self.baits.game_history(event.id) if event is not None else []
        open_game = event is not None and parse_timestamp(event.commence_time) > now
        if row.get("source") == "bait" and open_game and history:
            text += "\nStill tempting? Tap a side to take the bait again, or pass."
            rows.extend(latest_keyboard(event, history[-1]).inline_keyboard)
        elif open_game and has_line(event) and not history:
            text += "\nTake the bait?"
            rows.append(side_buttons(event, "baitre"))
        if (fix := misclick_button(row, now)) is not None:
            rows.append([fix])
        try:
            await query.edit_message_text(
                text, reply_markup=InlineKeyboardMarkup(rows) if rows else None
            )
        except TelegramError as error:
            log.info("Guess message not edited: %s", error)

    async def guess_fix(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """↩️ Misclick on an answered 🔮 question: switch the answer once."""
        del context
        query = update.callback_query
        _, guess_id = str(query.data).split(":", 1)
        now = utc_now()
        row = self.guesses.switch(guess_id, now)
        if row is None:
            await self._ack(
                query, "An answer can be switched once, within 30 minutes.", show_alert=True
            )
            return
        await self._ack(query)
        try:
            event = await self._bait_event(row["event_id"])
        except Exception as error:
            log.warning("Bait lines failed: %s", error)
            event = None
        now_line = spread_for(event, row["team"]) if event is not None else None
        await self._show_guess_result(query, row, event, now_line, now)

    async def announce_new_bait(self) -> None:
        """One message listing NBA games that just got their first line
        (Bovada, or BetOnline before Bovada posts), with both sides to tap.
        Each game is announced once; baited, started and pulled games are
        skipped; quiet hours hold them until 9 AM."""
        now = utc_now()
        if self._new_bait_at is not None and now - self._new_bait_at < NEW_BAIT_EVERY:
            return
        self._new_bait_at = now
        events = await self.bait_events()
        baited = self.baits.baited_events(event.id for event in events)
        available = {
            event.id: event
            for event in events
            if has_line(event)
            and parse_timestamp(event.commence_time) > now
            and event.id not in baited
        }
        first_run = not self.baits.has_seen_games()
        self.baits.note_new_games(list(available.values()), now, announced=first_run)
        if first_run:
            self.baits.mark_seeded(now)
            return
        if self._quiet(now):
            return
        ready = [
            row for row in self.baits.pending_new_games() if row["event_id"] in available
        ]
        if not ready:
            return
        newest = max(parse_timestamp(row["first_seen_at"]) for row in ready)
        oldest = min(parse_timestamp(row["first_seen_at"]) for row in ready)
        if now - newest < NEW_BAIT_SETTLE and now - oldest < NEW_BAIT_MAX_WAIT:
            return
        games = sorted(
            (available[row["event_id"]] for row in ready),
            key=lambda event: event.commence_time,
        )
        # Recorded first: a send that times out after delivery isn't repeated.
        self.baits.mark_announced((row["event_id"] for row in ready), now)
        revealed = self.baits.revealed_ids(event.id for event in games)
        await self._notify(
            format_new_bait(games, revealed, now, EASTERN),
            new_bait_keyboard(games, revealed),
            commence_time=games[0].commence_time,
        )

    async def bait_show(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """👀 on a new-bait message: show that game's line and sides; the
        other games stay as they were."""
        del context
        query = update.callback_query
        _, event_id = str(query.data).split(":", 1)
        now = utc_now()
        try:
            events = await self.bait_events()
        except Exception as error:
            log.exception("Bait lines failed")
            await query.answer(f"Couldn't load NBA lines: {error}"[:200], show_alert=True)
            return
        by_id = {event.id: event for event in events}
        target = next((event for event in events if event.id.startswith(event_id)), None)
        if target is None or parse_timestamp(target.commence_time) <= now:
            await query.answer("That game has tipped off or is gone.", show_alert=True)
            return
        if not has_line(target):
            await query.answer("Off the board right now; try again in a few minutes.", show_alert=True)
            return
        await query.answer()
        self.baits.mark_revealed(target, now)
        self._watch_line(target, now)
        # The message's games, in order, from its buttons.
        shown: list[MarketEvent] = []
        revealed = {target.id}
        for row in getattr(query.message.reply_markup, "inline_keyboard", None) or []:
            data = str(row[0].callback_data)
            prefix, _, rest = data.partition(":")
            game_id = rest.rsplit(":", 1)[-1] if prefix == "baitre" else rest
            event = next(
                (item for key, item in by_id.items() if key.startswith(game_id)), None
            )
            if event is None or event in shown:
                continue
            shown.append(event)
            if prefix == "baitre":
                revealed.add(event.id)
        if target not in shown:
            shown.append(target)
        try:
            await query.edit_message_text(
                format_new_bait(shown, revealed, now, EASTERN),
                reply_markup=new_bait_keyboard(shown, revealed),
            )
        except BadRequest as error:
            log.info("New bait message not edited: %s", error)

    async def check_books(self) -> None:
        """BetOnline vs Bovada and Hard Rock an hour before every NBA tip
        (the only Odds API use). Every game is recorded; a full-point
        divergence on a baited game is sent to you."""
        if self.odds is None:
            return
        now = utc_now()
        if self._books_scheduled_at is None or now - self._books_scheduled_at >= SCHEDULE_EVERY:
            self.books.schedule(
                await self.candidate_events(day_offsets=range(0, 2), sports=("nba",))
            )
            self._books_scheduled_at = now
        due = self.books.due(now)
        if not due:
            return
        latest = max(parse_timestamp(row["commence_time"]) for row in due)
        try:
            games = await self.odds.fetch(now, latest + timedelta(minutes=30))
        except ODDS_READ_ERRORS as error:
            # Like a game the books haven't listed: try again in 5 minutes
            # (until tip), not on every job tick.
            for row in due:
                self.books.retry_later(row["event_id"])
            log.warning(
                "Odds API book check failed (%s); %d game(s) retry in %d minutes",
                describe_odds_error(error),
                len(due),
                RETRY_EVERY.total_seconds() // 60,
            )
            return
        for row in due:
            game = match_game(row, games)
            if game is None or "BetOnline" not in game.lines:
                self.books.retry_later(row["event_id"])  # pulled, or not listed
                continue
            row = self.books.capture(row, game)
            history = self.baits.game_history(row["event_id"])
            if row["side"] is None or not history or self._quiet(now):
                continue
            takes = [item for item in history if item["action"] == "take"]
            self.books.mark_alerted(row["event_id"])
            await self._notify(
                format_divergence(row, takes[-1] if takes else None),
                commence_time=row["commence_time"],
                key=f"books:{row['event_id']}",
            )

    async def send_morning_catchup(self) -> None:
        """Once quiet hours end: one message with each baited game whose
        line moved a full point since your last tap (with its overnight path
        and both sides to tap) and Trapp & Cowboy picks that arrived."""
        now = utc_now()
        if self._quiet(now):
            return
        local = now.astimezone(PACIFIC)
        marker = self.config.state_dir / "bait-morning.json"
        try:
            done = json.loads(marker.read_text(encoding="utf-8")).get("day")
        except (OSError, ValueError):
            done = None
        day = local.date().isoformat()
        if done == day:
            return
        morning = datetime.combine(local.date(), QUIET_END, PACIFIC)
        watches = self.baits.upcoming_watches()
        # A restart late in the day doesn't send a stale catch-up.
        # Marked first: a send that times out after Telegram delivered it
        # must not be repeated on the next tick.
        marker.write_text(json.dumps({"day": day}), encoding="utf-8")
        if watches and now - morning < timedelta(hours=3):
            night = datetime.combine(
                local.date() - timedelta(days=1), QUIET_START, PACIFIC
            )
            await self._send_catchup(watches, night)

    async def _send_catchup(self, watches: list[dict[str, Any]], night: datetime) -> None:
        events = {
            event.id: event
            for event in await self._with_betonline(
                await self.candidate_events(day_offsets=range(0, 2), sports=("nba",))
            )
        }
        try:
            snapshots = await self.lines.history("nba", night - timedelta(days=1))
        except Exception as error:
            log.warning("Line history failed: %s", error)
            snapshots = []
        sections: list[str] = []
        rows: list[list[InlineKeyboardButton]] = []
        for watch in watches:
            history = self.baits.game_history(watch["event_id"])
            if not history:
                continue
            last = history[-1]
            event = events.get(watch["event_id"])
            game = f"{last['away_team']} @ {last['home_team']}"
            verb = "took" if last["action"] == "take" else "passed on"
            lines: list[str] = []
            moved = scheduled_move(event, last, watch) if event is not None else None
            if moved is not None:
                pick_type, line, price = side_quote(event, last["selection"])
                now_label = describe_bait(
                    {**last, "pick_type": pick_type, "line": line, "price": price,
                     "book": book_of(event)}
                )
                path = line_path(snapshots, event, last["selection"], night)
                lines.append(f"📈 {game}: you {verb} {describe_bait(last)}")
                if len(path) > 1:
                    lines.append(f"   overnight {format_path(path)}")
                lines.append(f"   now {now_label}")
                rows.append(side_buttons(event, "baitre", "🎣 "))
                if last["action"] == "take":
                    code = ("a" if last["selection"] == event.away_team else "h") + (
                        "b" if book_of(event) == "BetOnline" else ""
                    )
                    rows.append(
                        [
                            InlineKeyboardButton(
                                f"🙅 Pass on {side_label(last['selection'], pick_type, line)}",
                                callback_data=(
                                    f"baitpass:{code}:{encode_line(line)}:{event.id}"
                                )[:64],
                            )
                        ]
                    )
                self.baits.checked(watch["event_id"], alert_line=moved)
            views = self.pickers.views(
                last["event_id"], last["commence_time"], last["selection"], EASTERN
            )
            current = signature(views)
            if current != watch["picker_signature"]:
                nothing_yet = all(view.relation == "not_in" for view in views)
                if watch["picker_signature"] is not None or not nothing_yet:
                    if not lines:
                        lines.append(f"{game}: you {verb} {describe_bait(last)}")
                    lines.append(format_views(views, self.picker_records))
                self.baits.set_picker_signature(watch["event_id"], current)
            if lines:
                sections.append("\n".join(lines))
        if not sections:
            return
        await self._notify(
            "☀️ Overnight on your bait (11 PM–9 AM PT):\n\n" + "\n\n".join(sections),
            InlineKeyboardMarkup(rows) if rows else None,
            commence_time=min(watch["commence_time"] for watch in watches),
            key="catchup",
        )

    async def check_baited_lines(self) -> None:
        """Scheduled checks of baited games: alert with both sides at the
        new number when the line moved a full point since you last saw it."""
        due = self.baits.due_checks()
        if not due:
            return
        if self._quiet(utc_now()):
            # Held for the morning catch-up; the baseline stays your last tap.
            for watch in due:
                self.baits.checked(watch["event_id"])
            return
        events = {
            event.id: event
            for event in await self._with_betonline(
                await self.candidate_events(day_offsets=range(-1, 2), sports=("nba",))
            )
        }
        now = utc_now()
        for watch in due:
            event = events.get(watch["event_id"])
            history = self.baits.game_history(watch["event_id"])
            if (
                event is None
                or not history
                or parse_timestamp(event.commence_time) <= now
            ):
                self.baits.checked(watch["event_id"])
                continue
            last = history[-1]
            moved = scheduled_move(event, last, watch)
            if moved is None:
                self.baits.checked(watch["event_id"])
                continue
            # Asked as a guess, graded from the last number you actually saw:
            # an unanswered question's hidden number doesn't count as seen.
            self.baits.checked(watch["event_id"], alert_line=moved)
            pending = self.guesses.open_question(event.id)
            seen = (
                pending["prev_line"]
                if pending is not None and pending["source"] == "bait"
                else watch["alert_line"]
                if watch["alert_line"] is not None
                else spread_point(last["pick_type"], last["line"])
            )
            if abs(moved - seen) < ALERT_MOVE:
                continue  # back near the number you saw; the open question stands
            row, replaced = self.guesses.open_guess(
                {
                    "event_id": event.id,
                    "commence_time": event.commence_time,
                    "away_team": event.away_team,
                    "home_team": event.home_team,
                    "team": last["selection"],
                    "seen_line": seen,
                },
                moved,
                now,
                source="bait",
            )
            await self._retire_questions(replaced)
            await self._notify(
                format_bait_question(row, last, check_label(event.commence_time, now), EASTERN),
                question_keyboard(row),
                commence_time=event.commence_time,
                key=f"guess:{event.id}",
                kind="guess",
                ref=row["id"],
            )

    def _bait_text(
        self, bait: dict[str, Any], text: str, *, remember: bool = False
    ) -> str:
        """``text`` with where Trapp and Cowboy stand on the bait's game,
        shown only once you've made your first pick on it."""
        views = self.pickers.views(
            bait["event_id"], bait["commence_time"], bait["selection"], EASTERN
        )
        if remember:
            self.baits.set_picker_signature(bait["event_id"], signature(views))
        return f"{text}\n\n{format_views(views, self.picker_records)}"

    async def check_picker_updates(self) -> None:
        """Before tip, tell you once when Trapp's or Cowboy's picks on a
        baited game arrive or change after you last saw them (held for the
        morning catch-up during quiet hours)."""
        if self._quiet(utc_now()):
            return
        for watch in self.baits.upcoming_watches():
            history = self.baits.game_history(watch["event_id"])
            if not history:
                continue
            last = history[-1]
            views = self.pickers.views(
                last["event_id"], last["commence_time"], last["selection"], EASTERN
            )
            current = signature(views)
            if current == watch["picker_signature"]:
                continue
            nothing_yet = all(view.relation == "not_in" for view in views)
            previous = watch["picker_signature"]
            self.baits.set_picker_signature(watch["event_id"], current)
            if previous is not None or not nothing_yet:
                start = parse_timestamp(last["commence_time"]).astimezone(EASTERN)
                verb = "took" if last["action"] == "take" else "passed on"
                await self._notify(
                    f"👥 Picks update: {last['away_team']} @ {last['home_team']} "
                    f"({start:%-I:%M %p} ET). You {verb} {describe_bait(last)}.\n"
                    + format_views(views, self.picker_records),
                    commence_time=last["commence_time"],
                    key=f"picks:{last['event_id']}",
                )

    async def sync_picker_grades(self, limit: int = 80) -> None:
        """Grade Trapp's and Cowboy's finished side picks from the export
        against ESPN finals (for their records on and against teams)."""
        now = utc_now()
        due = self.picker_records.ungraded(
            self.pickers.load().get("picks") or [], now - timedelta(hours=3)
        )[:limit]
        finals: dict[str, list[FinalGame]] = {}
        for pick in due:
            date = (
                parse_timestamp(pick["commence_time_utc"]).astimezone(EASTERN).strftime("%Y%m%d")
            )
            if date not in finals:
                finals[date] = await self.espn.fetch_finals("nba", date)
            game = match_final(
                finals[date],
                away_team=pick["away_team"],
                home_team=pick["home_team"],
                commence_time=pick["commence_time_utc"],
            )
            if game is not None:
                self.picker_records.grade(pick, game.away_score, game.home_score, now)

    async def sync_book_results(self) -> None:
        """Grade BetOnline's side on each diverged game (and record every
        checked game's score)."""
        cache: dict[str, list[FinalGame]] = {}
        for row in self.books.due_results():
            date = (
                parse_timestamp(row["commence_time"])
                .astimezone(EASTERN)
                .strftime("%Y%m%d")
            )
            if date not in cache:
                cache[date] = await self.espn.fetch_finals("nba", date)
            game = match_final(
                cache[date],
                away_team=row["away_team"],
                home_team=row["home_team"],
                commence_time=row["commence_time"],
            )
            if game is None:
                self.books.defer_result(row["event_id"])
            else:
                self.books.settle(row, game)

    async def sync_baits(self) -> None:
        """Save each baited side's closing number, then grade it."""
        closes = self.baits.due_closes()
        sheet: list[MarketEvent] | None = None
        if closes:
            try:
                sheet = await self.lines.fetch("nba")
            except Exception as error:  # grade anyway; the close waits
                log.warning("Bait closing lines failed: %s", error)
        if sheet is not None:
            for bait in closes:
                line = match_event(
                    sheet,
                    event_id=bait["event_id"],
                    away_team=bait["away_team"],
                    home_team=bait["home_team"],
                    commence_time=bait["commence_time"],
                )
                side = "away" if bait["selection"] == bait["away_team"] else "home"
                self.baits.record_close(bait["id"], line, side)
        cache: dict[str, list[FinalGame]] = {}
        for bait in self.baits.due_results():
            date = (
                parse_timestamp(bait["commence_time"])
                .astimezone(EASTERN)
                .strftime("%Y%m%d")
            )
            if date not in cache:
                cache[date] = await self.espn.fetch_finals(bait["sport"], date)
            game = match_final(
                cache[date],
                away_team=bait["away_team"],
                home_team=bait["home_team"],
                commence_time=bait["commence_time"],
            )
            if game is None:
                self.baits.defer_result(bait["id"])
            else:
                self.baits.settle(bait["id"], game)

    def application(self) -> Application:
        application = (
            Application.builder()
            .token(self.config.bot_token)
            .concurrent_updates(True)
            # Telegram's API sometimes answers slowly; the 5 s defaults
            # turned delivered messages into timeouts.
            .connect_timeout(15)
            .read_timeout(30)
            .write_timeout(30)
            .pool_timeout(15)
            .post_init(self.post_init)
            .post_shutdown(self.post_shutdown)
            .build()
        )
        for name, handler in (
            ("start", self.start),
            ("help", self.help),
            ("games", self.games),
            ("recent", self.recent),
            ("stats", self.stats),
            ("learnings", self.learnings),
            ("reparse", self.reparse),
            ("void", self.void),
            ("bait", self.bait_board),
            ("baitstats", self.bait_stats),
        ):
            application.add_handler(
                CommandHandler(name, self.authorized(handler))
            )
        application.add_handler(
            CallbackQueryHandler(
                self.authorized(self.choose), pattern=r"^(parse|trash|summary):"
            )
        )
        application.add_handler(
            CallbackQueryHandler(
                self.authorized(self.omitted_bet), pattern=r"^(keepbet|waslean):"
            )
        )
        application.add_handler(
            CallbackQueryHandler(
                self.authorized(self.choose_game), pattern=r"^game:"
            )
        )
        application.add_handler(
            CallbackQueryHandler(
                self.authorized(self.remove), pattern=r"^remove:"
            )
        )
        application.add_handler(
            CallbackQueryHandler(
                self.authorized(self.reparse_button), pattern=r"^reparse:"
            )
        )
        for pattern, handler in (
            (r"^bait:", self.bait_take),
            (r"^baitre:", self.bait_take),
            (r"^baitpass:", self.bait_take),
            (r"^baitline:", self.bait_latest),
            (r"^baittag:", self.bait_tag),
            (r"^baitwhy:", self.bait_why),
            (r"^baitundo:", self.bait_undo),
            (r"^baitshow:", self.bait_show),
            (r"^baitshowb:", self.bait_board_show),
            (r"^guess:", self.guess_answer),
            (r"^guessfix:", self.guess_fix),
        ):
            application.add_handler(
                CallbackQueryHandler(self.authorized(handler), pattern=pattern)
            )
        application.add_handler(
            MessageHandler(
                filters.VOICE | filters.AUDIO | filters.Document.AUDIO,
                self.authorized(self.receive_audio),
            )
        )
        application.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND,
                self.authorized(self.receive_text),
            )
        )
        return application


def main() -> None:
    config = Config.from_env()
    bot = DecisionBot(
        config,
        DecisionStore(config.database_path),
        transcriber=WhisperTranscriber(config.whisper_model, config.model_dir),
        claude=ClaudeClient(
            config.claude_binary,
            config.claude_model,
            config.claude_effort,
            config.claude_timeout_seconds,
            config.claude_workdir,
        ),
        lines=SheetLines(config.google_credentials, config.lines_sheet_id),
        espn=EspnClient(),
        odds=OddsClient(config.odds_api_key) if config.odds_api_key else None,
    )
    bot.application().run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

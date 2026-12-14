"""Pell (NHL bait tracker): a hidden-line board of NHL moneylines.

``/bait`` lists today's and the next two days' NHL games (Eastern time) with
every line hidden. Tapping 👀 reveals one game's Bovada moneyline (or all of
them) and turns its button into the two sides; tapping a side logs it as bait
at the price on the button. Picks are graded from ESPN finals and summarized
by ``/stats``. Pell never sends a message you didn't ask for.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from .board import (
    board_keyboard,
    board_window,
    describe_pick,
    format_board,
    format_confirmation,
    format_stats,
    is_open,
    side_buttons,
    undo_keyboard,
)
from .bovada import BovadaClient
from .config import Config
from .espn import EspnClient, find_result
from .models import Game, format_price, parse_timestamp, utc_now
from .store import Store


log = logging.getLogger(__name__)

EASTERN = ZoneInfo("America/New_York")
# Bovada is read at most this often; taps inside it reuse the last read.
FETCH_TTL_S = 30.0
# A game is looked up on ESPN once it has been going this long.
GRADE_AFTER = timedelta(hours=2, minutes=30)

Handler = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]

HELP = (
    "🏒 Pell tracks NHL moneyline bait.\n\n"
    "/bait lists today's and the next two days' games with every line hidden. "
    "Think about a game first, then tap 👀 to see its Bovada moneyline, and tap "
    "the side that looks too easy to pass up. It's logged at the price on the "
    "button. ↩️ Undo & re-pick fixes a mis-tap before puck drop.\n\n"
    "/stats shows the record (1 unit per pick at your price), by price range "
    "and home or road. Picks are graded from ESPN finals; overtime and "
    "shootouts count, as they do for a moneyline."
)


class PellBot:
    def __init__(
        self,
        config: Config,
        store: Store,
        bovada: BovadaClient | None = None,
        espn: EspnClient | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.bovada = bovada or BovadaClient()
        self.espn = espn or EspnClient()
        self._present: set[str] = set()
        self._fetched_at = 0.0
        self._fetch_lock = asyncio.Lock()

    # --- plumbing ---------------------------------------------------------

    def authorized(self, handler: Handler) -> Handler:
        async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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

    async def refresh(self, force: bool = False) -> set[str]:
        """Read Bovada (unless read in the last FETCH_TTL_S), save the games,
        and return the ids currently posted."""
        async with self._fetch_lock:
            if force or time.monotonic() - self._fetched_at > FETCH_TTL_S:
                games = await self.bovada.games()
                self.store.save_games(games, utc_now())
                self._present = {game.id for game in games}
                self._fetched_at = time.monotonic()
            return self._present

    def board(self, present: set[str]) -> tuple[str, Any, list[Game]]:
        now = utc_now()
        games = self.store.games_between(*board_window(now, EASTERN))
        revealed = self.store.revealed_ids()
        picks = self.store.picks_for(game.id for game in games)
        return (
            format_board(games, present, revealed, picks, now, EASTERN),
            board_keyboard(games, present, revealed, picks, now),
            games,
        )

    async def _redraw(self, query: Any, present: set[str]) -> None:
        text, keyboard, _ = self.board(present)
        try:
            await query.edit_message_text(text, reply_markup=keyboard)
        except BadRequest as error:
            log.info("Board not edited: %s", error)

    # --- commands ---------------------------------------------------------

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        await update.message.reply_text(HELP)

    async def bait(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        try:
            present = await self.refresh(force=True)
        except Exception as error:
            log.exception("Bovada read failed")
            await update.message.reply_text(f"⚠️ Couldn't load NHL lines: {error}"[:500])
            return
        text, keyboard, games = self.board(present)
        if not games:
            await update.message.reply_text(
                "No NHL games on Bovada for today or the next two days."
            )
            return
        await update.message.reply_text(text, reply_markup=keyboard)

    async def stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        await update.message.reply_text(format_stats(self.store.all_picks(), EASTERN))

    # --- buttons ----------------------------------------------------------

    async def show(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """👀: reveal one game's line (or every hidden one, ``*``)."""
        del context
        query = update.callback_query
        _, event_id = str(query.data).split(":", 1)
        try:
            present = await self.refresh()
        except Exception as error:
            log.exception("Bovada read failed")
            await query.answer(f"Couldn't load NHL lines: {error}"[:200], show_alert=True)
            return
        now = utc_now()
        _, _, games = self.board(present)
        targets = [
            game
            for game in games
            if is_open(game, present, now) and (event_id == "*" or game.id == event_id)
        ]
        if not targets:
            await query.answer("That game has started or is off the board.", show_alert=True)
            await self._redraw(query, present)
            return
        await query.answer()
        for game in targets:
            self.store.reveal(game, now)
        await self._redraw(query, present)

    async def pick(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A side tapped on the board (``pick``) or after an undo (``repick``)."""
        del context
        query = update.callback_query
        action, side, raw_price, event_id = str(query.data).split(":", 3)
        try:
            present = await self.refresh()
        except Exception as error:
            log.exception("Bovada read failed")
            await query.answer(f"Couldn't load NHL lines: {error}"[:200], show_alert=True)
            return
        now = utc_now()
        game = self.store.game(event_id)
        if game is None or not is_open(game, present, now):
            await query.answer("That game has started or is off the board.", show_alert=True)
            if action == "pick":
                await self._redraw(query, present)
            return
        pick = self.store.record_pick(game, side, int(raw_price), game.price(side), now)
        if pick is None:
            await query.answer("You already took a side in this game.", show_alert=True)
            return
        await query.answer(f"🎣 {describe_pick(pick)}")
        text = format_confirmation(pick, game.price(side), EASTERN)
        if action == "repick":
            await query.edit_message_text(text, reply_markup=undo_keyboard(pick))
            return
        await self._redraw(query, present)
        await query.message.reply_text(text, reply_markup=undo_keyboard(pick))

    async def undo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """↩️ on a confirmation: delete the pick and offer both sides again at
        Bovada's current price."""
        del context
        query = update.callback_query
        pick = self.store.delete_pick(int(str(query.data).split(":", 1)[1]), utc_now())
        if pick is None:
            await query.answer("Too late to undo: the puck has dropped.", show_alert=True)
            return
        await query.answer("Removed")
        text = f"↩️ Removed {describe_pick(pick)} ({pick['away']} @ {pick['home']})."
        try:
            present = await self.refresh()
        except Exception:
            log.exception("Bovada read failed")
            await query.edit_message_text(text + " Send /bait to pick again.")
            return
        game = self.store.game(pick["event_id"])
        if game is None or not is_open(game, present, utc_now()):
            await query.edit_message_text(text + " The game is off the board now.")
            return
        await query.edit_message_text(
            text + " Pick again at Bovada's current price:",
            reply_markup=InlineKeyboardMarkup([side_buttons(game, "repick")]),
        )

    # --- grading ----------------------------------------------------------

    async def grade_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        try:
            await self.grade()
        except Exception:
            log.exception("Grading failed")

    async def grade(self) -> int:
        now = utc_now()
        pending = self.store.ungraded(now - GRADE_AFTER)
        results_by_day: dict[date, list] = {}
        graded = 0
        for pick in pending:
            day = parse_timestamp(pick["start"]).astimezone(EASTERN).date()
            if day not in results_by_day:
                try:
                    results_by_day[day] = await self.espn.results(day)
                except Exception:
                    log.exception("ESPN scoreboard failed for %s", day)
                    results_by_day[day] = []
            result = find_result(results_by_day[day], pick["away"], pick["home"])
            if result is None:
                continue
            if result.status == "void":
                outcome = "void"
            else:
                mine, theirs = (
                    (result.away_score, result.home_score)
                    if pick["side"] == "a"
                    else (result.home_score, result.away_score)
                )
                outcome = "win" if mine > theirs else "loss"
            self.store.grade(pick["id"], outcome, result.away_score, result.home_score, now)
            log.info(
                "Graded pick %s %s %s: %s",
                pick["id"], pick["team"], format_price(pick["price"]), outcome,
            )
            graded += 1
        return graded

    # --- wiring -----------------------------------------------------------

    async def post_init(self, application: Application) -> None:
        self.store.initialize()
        identity = await application.bot.get_me()
        if identity.username != self.config.expected_username:
            raise RuntimeError(
                f"Pell identity mismatch: expected @{self.config.expected_username}, "
                f"got @{identity.username}"
            )
        await application.bot.set_my_commands(
            [
                BotCommand("bait", "NHL games with hidden lines; pick the tempting side"),
                BotCommand("stats", "NHL bait record"),
                BotCommand("help", "How Pell works"),
            ]
        )
        assert application.job_queue is not None
        application.job_queue.run_repeating(
            self.grade_job,
            interval=self.config.grade_interval_seconds,
            first=60,
            name="pell-grade",
        )

    def application(self) -> Application:
        application = (
            Application.builder()
            .token(self.config.bot_token)
            .post_init(self.post_init)
            .build()
        )
        for name, handler in (
            ("start", self.start),
            ("help", self.start),
            ("bait", self.bait),
            ("games", self.bait),
            ("stats", self.stats),
        ):
            application.add_handler(CommandHandler(name, self.authorized(handler)))
        for pattern, handler in (
            (r"^show:", self.show),
            (r"^(re)?pick:", self.pick),
            (r"^undo:", self.undo),
        ):
            application.add_handler(
                CallbackQueryHandler(self.authorized(handler), pattern=pattern)
            )
        return application


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = Config.from_env()
    bot = PellBot(config, Store(config.database_path))
    bot.application().run_polling(allowed_updates=[Update.CALLBACK_QUERY, Update.MESSAGE])


if __name__ == "__main__":
    main()

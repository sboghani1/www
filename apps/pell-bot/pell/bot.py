"""Pell (NHL bait tracker): a hidden-line board of NHL moneylines.

``/bait`` lists today's and the next two days' NHL games (Eastern time) with
every line hidden. Tapping 👀 reveals one game's Bovada moneyline (or all of
them) and turns its button into the two sides; tapping a side logs it as bait
at the price on the button. Picks are graded from ESPN finals.

Pell is invite-only: the owner (``TELEGRAM_ALLOWED_USER_ID``) sends
``/invite`` for a single-use link. Each member has their own reveals, picks
and ``/stats``. Everyone's picks are visible on the board and in ``/picks``,
but another member's pick (and its price) shows only on a game whose line you
have seen yourself.

Unasked, Pell only tells the inviter that someone joined and sends 🆕 alerts:
Bovada is read every 5 minutes, and games that get a moneyline for the first
time are batched (sent once no new game appeared for 15 minutes, or an hour
after the first) to every member as hidden lines with 👀 buttons. Alerts wait
out quiet hours, 11 PM-9 AM: Pacific for the owner, Eastern for the others.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, TelegramError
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
    display_name,
    format_board,
    format_confirmation,
    format_everyone,
    format_new_games,
    format_members,
    format_stats,
    is_open,
    members_keyboard,
    side_buttons,
    undo_keyboard,
)
from .bovada import BovadaClient
from .config import Config
from .espn import EspnClient, find_result
from .models import Game, format_price, parse_timestamp, utc_now
from .store import INVITE_TTL, Store


log = logging.getLogger(__name__)

EASTERN = ZoneInfo("America/New_York")
PACIFIC = ZoneInfo("America/Los_Angeles")
# 🆕 alerts: Bovada poll cadence and batching, and quiet hours (local time).
POLL_INTERVAL_S = 300
BATCH_QUIET = timedelta(minutes=15)
BATCH_LONGEST = timedelta(hours=1)
QUIET_START_HOUR = 23
QUIET_END_HOUR = 9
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
    "🆕 When Bovada posts lines for new games, Pell sends them to you with the "
    "lines hidden, the same way (never between 11 PM and 9 AM).\n\n"
    "/picks shows everyone's picks. Someone else's pick shows only on games "
    "you've revealed, picked, or that have started, so it never gives a line "
    "away.\n\n"
    "/stats shows your own record (1 unit per pick at your price), by price "
    "range and home or road. Picks are graded from ESPN finals; overtime and "
    "shootouts count, as they do for a moneyline."
)
OWNER_HELP = (
    "\n\nOwner: /invite makes a single-use invite link (valid 7 days); "
    "/members lists members, with a button to remove one."
)
NOT_INVITED = "🏒 Pell is invite-only. Ask the person who runs it for an invite link."


def _name(user: Any) -> str:
    return display_name(user.first_name, user.username, user.id)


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
        self.username = config.expected_username
        self._present: set[str] = set()
        self._fetched_at = 0.0
        self._fetch_lock = asyncio.Lock()

    @property
    def owner_id(self) -> int:
        return self.config.allowed_user_id

    # --- plumbing ---------------------------------------------------------

    def _private(self, update: Update) -> bool:
        chat = update.effective_chat
        return (
            update.effective_user is not None
            and chat is not None
            and chat.type == ChatType.PRIVATE
        )

    def authorized(self, handler: Handler, owner_only: bool = False) -> Handler:
        """Members only (or the owner only), in a private chat."""

        async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            user = update.effective_user
            allowed = self._private(update) and (
                user.id == self.owner_id
                if owner_only
                else self.store.member(user.id) is not None
            )
            if not allowed:
                log.warning(
                    "Rejected update user=%s chat=%s",
                    user.id if user else None,
                    update.effective_chat.type if update.effective_chat else None,
                )
                if update.callback_query is not None:
                    await update.callback_query.answer(NOT_INVITED, show_alert=True)
                return
            self.store.update_name(user.id, _name(user), user.username)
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

    def board(
        self, user_id: int, present: set[str], alert_message: int | None = None
    ) -> tuple[str, Any, list[Game]]:
        """/bait's board, or with ``alert_message`` that 🆕 alert's games."""
        now = utc_now()
        games = (
            self.store.alert_games(user_id, alert_message)
            if alert_message is not None
            else self.store.games_between(*board_window(now, EASTERN))
        )
        ids = [game.id for game in games]
        revealed = self.store.revealed_ids(user_id)
        picks = self.store.picks_for(user_id, ids)
        others = self.store.others_picks(user_id, ids)
        render = format_new_games if alert_message is not None else format_board
        return (
            render(games, present, revealed, picks, now, EASTERN, others),
            board_keyboard(
                games, present, revealed, picks, now, "a" if alert_message is not None else ""
            ),
            games,
        )

    async def _redraw(
        self, query: Any, user_id: int, present: set[str], alert: bool = False
    ) -> None:
        text, keyboard, _ = self.board(
            user_id, present, query.message.message_id if alert else None
        )
        try:
            await query.edit_message_text(text, reply_markup=keyboard)
        except BadRequest as error:
            log.info("Board not edited: %s", error)

    # --- commands ---------------------------------------------------------

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/start, or /start <code> from an invite link."""
        if not self._private(update):
            return
        user = update.effective_user
        if self.store.member(user.id) is None:
            code = (context.args or [""])[0]
            inviter = (
                self.store.redeem_invite(code, user.id, _name(user), user.username, utc_now())
                if code
                else None
            )
            if inviter is None:
                log.warning("Rejected /start user=%s code=%s", user.id, bool(code))
                await update.message.reply_text(
                    NOT_INVITED
                    if not code
                    else "🏒 That invite link was already used or has expired. Ask for a new one."
                )
                return
            log.info("User %s joined Pell (invited by %s)", user.id, inviter)
            await update.message.reply_text(f"✅ Welcome to Pell, {_name(user)}!\n\n{HELP}")
            try:
                await context.bot.send_message(inviter, f"✅ {_name(user)} joined Pell.")
            except TelegramError as error:
                log.info("Join notice not sent: %s", error)
            return
        self.store.update_name(user.id, _name(user), user.username)
        await update.message.reply_text(HELP + (OWNER_HELP if user.id == self.owner_id else ""))

    async def bait(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        try:
            present = await self.refresh(force=True)
        except Exception as error:
            log.exception("Bovada read failed")
            await update.message.reply_text(f"⚠️ Couldn't load NHL lines: {error}"[:500])
            return
        text, keyboard, games = self.board(update.effective_user.id, present)
        if not games:
            await update.message.reply_text(
                "No NHL games on Bovada for today or the next two days."
            )
            return
        await update.message.reply_text(text, reply_markup=keyboard)

    async def everyone(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """/picks: every member's picks from yesterday through the board."""
        del context
        user_id = update.effective_user.id
        now = utc_now()
        start, end = board_window(now, EASTERN)
        games = self.store.games_between(start - timedelta(days=1), end)
        ids = [game.id for game in games]
        await update.message.reply_text(
            format_everyone(
                games,
                self.store.revealed_ids(user_id),
                self.store.picks_for(user_id, ids),
                self.store.others_picks(user_id, ids),
                now,
                EASTERN,
            )
        )

    async def stats(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        await update.message.reply_text(
            format_stats(self.store.all_picks(update.effective_user.id), EASTERN)
        )

    async def invite(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        code = self.store.create_invite(update.effective_user.id, utc_now())
        await update.message.reply_text(
            "🎟 Pell invite. Send this link to one person. It works once and "
            f"expires in {INVITE_TTL.days} days:\n"
            f"https://t.me/{self.username}?start={code}"
        )

    async def members(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        members = self.store.members()
        await update.message.reply_text(
            format_members(members, self.owner_id, EASTERN),
            reply_markup=members_keyboard(members, self.owner_id),
        )

    # --- buttons ----------------------------------------------------------

    async def remove(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """🚫 on /members (owner only). Their picks stay in the history."""
        del context
        query = update.callback_query
        user_id = int(str(query.data).split(":", 1)[1])
        removed = None if user_id == self.owner_id else self.store.remove_member(user_id)
        await query.answer(f"Removed {removed['name']}" if removed else "Not a member")
        members = self.store.members()
        try:
            await query.edit_message_text(
                format_members(members, self.owner_id, EASTERN),
                reply_markup=members_keyboard(members, self.owner_id),
            )
        except BadRequest as error:
            log.info("Members not edited: %s", error)

    async def show(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """👀: reveal one game's line (or every hidden one, ``*``) to you, on
        the board (``show``) or a 🆕 alert (``ashow``)."""
        del context
        query = update.callback_query
        user_id = update.effective_user.id
        action, event_id = str(query.data).split(":", 1)
        alert = action == "ashow"
        try:
            present = await self.refresh()
        except Exception as error:
            log.exception("Bovada read failed")
            await query.answer(f"Couldn't load NHL lines: {error}"[:200], show_alert=True)
            return
        now = utc_now()
        _, _, games = self.board(
            user_id, present, query.message.message_id if alert else None
        )
        targets = [
            game
            for game in games
            if is_open(game, present, now) and (event_id == "*" or game.id == event_id)
        ]
        if not targets:
            await query.answer("That game has started or is off the board.", show_alert=True)
            await self._redraw(query, user_id, present, alert)
            return
        await query.answer()
        for game in targets:
            self.store.reveal(user_id, game, now)
        await self._redraw(query, user_id, present, alert)

    async def pick(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """A side tapped on the board (``pick``), a 🆕 alert (``apick``), or
        after an undo (``repick``)."""
        del context
        query = update.callback_query
        user_id = update.effective_user.id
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
            if action != "repick":
                await self._redraw(query, user_id, present, action == "apick")
            return
        pick = self.store.record_pick(user_id, game, side, int(raw_price), game.price(side), now)
        if pick is None:
            await query.answer("You already took a side in this game.", show_alert=True)
            return
        await query.answer(f"🎣 {describe_pick(pick)}")
        text = format_confirmation(
            pick,
            game.price(side),
            EASTERN,
            self.store.others_picks(user_id, [game.id]).get(game.id),
        )
        if action == "repick":
            await query.edit_message_text(text, reply_markup=undo_keyboard(pick))
            return
        await self._redraw(query, user_id, present, action == "apick")
        await query.message.reply_text(text, reply_markup=undo_keyboard(pick))

    async def undo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """↩️ on a confirmation: delete the pick and offer both sides again at
        Bovada's current price."""
        del context
        query = update.callback_query
        pick = self.store.delete_pick(
            update.effective_user.id, int(str(query.data).split(":", 1)[1]), utc_now()
        )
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

    # --- 🆕 alerts ---------------------------------------------------------

    def quiet(self, user_id: int, now: Any) -> bool:
        zone = PACIFIC if user_id == self.owner_id else EASTERN
        hour = now.astimezone(zone).hour
        return hour >= QUIET_START_HOUR or hour < QUIET_END_HOUR

    async def alert_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            await self.alerts(context.bot)
        except Exception:
            log.exception("New-game alerts failed")

    async def alerts(self, bot: Any) -> int:
        """Poll Bovada, batch newly posted games, and send each member who is
        outside quiet hours the games they haven't seen. Returns messages sent."""
        present = await self.refresh(force=True)
        now = utc_now()
        _, end = board_window(now, EASTERN)
        open_games = [
            game
            for game in self.store.games_between(now, end)
            if is_open(game, present, now)
        ]
        if self.store.note_new_games(open_games, now):
            log.info("New NHL games with lines found")
        self.store.close_batch(now, BATCH_QUIET, BATCH_LONGEST)
        sent = 0
        for member in self.store.members():
            user_id = member["user_id"]
            if self.quiet(user_id, now):
                continue
            games = [
                game
                for game in self.store.alert_candidates(user_id)
                if is_open(game, present, now)
            ]
            if not games:
                continue
            ids = [game.id for game in games]
            text = format_new_games(
                games, present, set(), {}, now, EASTERN,
                self.store.others_picks(user_id, ids),
            )
            keyboard = board_keyboard(games, present, set(), {}, now, "a")
            try:
                message = await bot.send_message(user_id, text, reply_markup=keyboard)
            except Forbidden as error:
                # Blocked the bot or never started it: don't retry these games.
                log.warning("New-game alert to %s refused: %s", user_id, error)
                self.store.record_alert(user_id, ids, None, now)
                continue
            except TelegramError as error:
                log.warning("New-game alert to %s failed, retrying later: %s", user_id, error)
                continue
            self.store.record_alert(user_id, ids, message.message_id, now)
            sent += 1
        return sent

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
        self.store.initialize(self.owner_id, utc_now())
        identity = await application.bot.get_me()
        if identity.username != self.config.expected_username:
            raise RuntimeError(
                f"Pell identity mismatch: expected @{self.config.expected_username}, "
                f"got @{identity.username}"
            )
        commands = [
            BotCommand("bait", "NHL games with hidden lines; pick the tempting side"),
            BotCommand("picks", "Everyone's Pell picks"),
            BotCommand("stats", "Your NHL bait record"),
            BotCommand("help", "How Pell works"),
        ]
        await application.bot.set_my_commands(commands)
        await application.bot.set_my_commands(
            commands
            + [
                BotCommand("invite", "Make a single-use invite link"),
                BotCommand("members", "List or remove members"),
            ],
            scope=BotCommandScopeChat(self.owner_id),
        )
        assert application.job_queue is not None
        application.job_queue.run_repeating(
            self.grade_job,
            interval=self.config.grade_interval_seconds,
            first=60,
            name="pell-grade",
        )
        application.job_queue.run_repeating(
            self.alert_job, interval=POLL_INTERVAL_S, first=45, name="pell-alerts"
        )

    def application(self) -> Application:
        application = (
            Application.builder()
            .token(self.config.bot_token)
            .post_init(self.post_init)
            .build()
        )
        application.add_handler(CommandHandler(["start", "help"], self.start))
        for name, handler in (
            ("bait", self.bait),
            ("games", self.bait),
            ("picks", self.everyone),
            ("stats", self.stats),
        ):
            application.add_handler(CommandHandler(name, self.authorized(handler)))
        for name, handler in (("invite", self.invite), ("members", self.members)):
            application.add_handler(
                CommandHandler(name, self.authorized(handler, owner_only=True))
            )
        for pattern, handler, owner_only in (
            (r"^a?show:", self.show, False),
            (r"^(re|a)?pick:", self.pick, False),
            (r"^undo:", self.undo, False),
            (r"^remove:", self.remove, True),
        ):
            application.add_handler(
                CallbackQueryHandler(
                    self.authorized(handler, owner_only=owner_only), pattern=pattern
                )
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

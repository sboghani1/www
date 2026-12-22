"""Private chat interface. Unsolicited delivery requires the explicit one-photo send flag."""
import asyncio
import hashlib
import os
import time
from pathlib import Path
from urllib.error import URLError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler, CommandHandler

from .card import png, prompt
from .espn import halftime
from .watch import load_summary


def allowed(update, user):
    return bool(update.effective_chat and update.effective_chat.type == "private"
                and update.effective_chat.id == user and update.effective_user
                and update.effective_user.id == user)


def photo_keyboard(card, options, selected=None):
    rows = [[InlineKeyboardButton(("✓ " if selected == i else "") + text,
                                 callback_data=f"photo:{card}:{i}")]
            for i, text in enumerate(options, 1)]
    rows.append([InlineKeyboardButton("Undo", callback_data=f"photo:{card}:undo")])
    return InlineKeyboardMarkup(rows)


async def send_photo_once(store, bot, user, path, caption, first, second):
    if not caption.strip() or len(caption) > 1024 or not all(x.strip() for x in (first, second)) or first == second:
        raise ValueError("Provide a photo caption and two distinct, nonempty option labels.")
    data = Path(path).read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Expected a PNG practice card.")
    chat = await bot.get_chat(user)
    if chat.type != "private" or chat.id != user:
        raise ValueError("The recipient is not the configured private chat.")
    options = (first, second)
    card = store.reserve_photo(bot.id, user, hashlib.sha256(data).hexdigest(), options)
    msg = await bot.send_photo(chat_id=user, photo=data, caption=caption,
                               reply_markup=photo_keyboard(card, options))
    store.confirm_photo(card, msg.message_id)
    print(f"Practice photo delivered (message {msg.message_id}).", flush=True)


def configured_app(store, send_practice=None):
    user = int(os.environ["LIVE_BET_USER_ID"])
    if user <= 0:
        raise ValueError("LIVE_BET_USER_ID must be a positive private user ID")
    token = os.environ["LIVE_BET_BOT_TOKEN"].strip()
    expected = os.environ["LIVE_BET_BOT_USERNAME"].strip().lstrip("@").lower()
    if not token or not expected:
        raise ValueError("set a dedicated bot token and expected username")

    async def verify(app):
        if app.bot.username.lower() != expected:
            raise RuntimeError("Telegram username does not match the configured practice bot")
        if send_practice is not None:
            await send_photo_once(store, app.bot, user, *send_practice)

    async def command(update, context):
        if not allowed(update, user):
            return
        msg = update.effective_message
        cmd = msg.text.split()[0].split("@")[0][1:].lower()
        if cmd in {"start", "help"}:
            await msg.reply_text("Halftime practice only; no wagers.\n/live — fresh halftime cards\n"
                                 "/replay — completed games, scores hidden until you pick\n"
                                 "/results — your last ten choices")
        elif cmd == "results":
            await msg.reply_text("\n\n".join(store.recent(user)) or "No practice picks yet.")
        else:
            ids = store.available(user, cmd, time.time())
            if not ids:
                await msg.reply_text("No fresh halftime quotes." if cmd == "live" else "No unplayed replays.")
                return
            # Use page arguments rather than dropping older or stats-only replays.
            try:
                page = max(1, int(context.args[0])) if context.args else 1
            except ValueError:
                await msg.reply_text(f"Use /{cmd} followed by a page number.")
                return
            cards = [store.board(i) for i in ids[(page-1)*10:page*10]]
            if not cards:
                await msg.reply_text("No cards on that page.")
                return
            rows = [[InlineKeyboardButton(
                f"{b.half.start[:10]} · {' @ '.join(b.half.abbr)}" +
                ("" if b.capture else " · stats only"), callback_data=f"open:{cmd}:{b.id}")]
                for b in cards]
            more = f"\nMore: /{cmd} {page+1}" if page * 10 < len(ids) else ""
            await msg.reply_text(f"{cmd.title()} · Choose a game.{more}", reply_markup=InlineKeyboardMarkup(rows))

    async def callback(update, context):
        if not allowed(update, user):
            return
        query = update.callback_query
        action, mode, card_id, *rest = query.data.split(":")
        card = int(card_id)
        try:
            board = store.board(card)
            if mode == "live":
                if card not in store.available(user, mode, time.time()):
                    raise ValueError("This offer is no longer live.")
                try:
                    summary = await asyncio.to_thread(load_summary, board.half.sport, board.half.event)
                except (URLError, TimeoutError):
                    raise ValueError("Cannot confirm halftime. No pick recorded.") from None
                if not halftime(summary["header"]["competitions"][0]["status"]):
                    store.unlist(board.half.sport, board.half.event)
                    raise ValueError("Halftime has ended or is unconfirmed.")
            if action == "open":
                board = store.issue(user, card, mode, time.time())
                caption, buttons = prompt(board, mode)
                markup = InlineKeyboardMarkup([[InlineKeyboardButton(s, callback_data=f"pick:{mode}:{card}:{i}")
                                               for s, i in row] for row in buttons]) if buttons else None
                await query.answer()
                await query.message.reply_photo(png(board.half), caption=caption, reply_markup=markup)
            else:
                result = store.pick(user, card, mode, int(rest[0]), time.time())
                await query.answer("Choice locked")
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(result)
        except ValueError as exc:
            await query.answer(str(exc)[:180], show_alert=True)

    async def photo_callback(update, context):
        if not allowed(update, user):
            return
        query = update.callback_query
        _, card_id, action = query.data.split(":")
        selected = None if action == "undo" else int(action)
        try:
            options = store.choose_photo(int(card_id), context.bot.id, user, query.message.message_id, selected)
        except ValueError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        await query.answer()
        markup = photo_keyboard(int(card_id), options, selected)
        if query.message.reply_markup != markup:
            try:
                await query.edit_message_reply_markup(reply_markup=markup)
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise

    app = Application.builder().token(token).post_init(verify).build()
    app.add_handler(CommandHandler(["start", "help", "live", "replay", "results"], command))
    app.add_handler(CallbackQueryHandler(callback, pattern=r"^(?:open:(?:live|replay):\d+|pick:(?:live|replay):\d+:(?:-1|[0-7]))$"))
    app.add_handler(CallbackQueryHandler(photo_callback, pattern=r"^photo:[1-9]\d*:(?:1|2|undo)$"))
    return app


def run(store, send_practice=None):
    configured_app(store, send_practice).run_polling(allowed_updates=["message", "callback_query"])

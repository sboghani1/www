"""Owner DM and explicitly authorized private-group practice photos."""
import asyncio
import hashlib
import logging
import os
import re
import time
from pathlib import Path
from urllib.error import URLError

from telegram import Bot, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, InputMediaPhoto
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, PollAnswerHandler
from telegram.helpers import create_deep_linked_url

from .card import png, prompt
from .espn import halftime
from .first_half import NotPlaying
from .game_picker import FEED_ERRORS, first_half_card, live_games
from .keychain import configured_token
from .watch import load_summary

ALLOWED_UPDATES = ["message", "callback_query", "poll_answer"]
CHOOSE_GAME = InlineKeyboardMarkup([[InlineKeyboardButton("🏀🏈 Choose a game", callback_data="games:list")]])


def allowed(update, user):
    return bool(update.effective_chat and update.effective_chat.type == "private"
                and update.effective_chat.id == user and update.effective_user
                and update.effective_user.id == user)


def photo_keyboard(card, options, selected=None, *, group=None, username=None):
    rows = []
    prefix = "vote" if group is not None else "photo"
    for i, text in enumerate(options, 1):
        if group is None and selected == i:
            text = f"✓ {text}"
        rows.append([InlineKeyboardButton(text, callback_data=f"{prefix}:{card}:{i}")])
    rows.append([InlineKeyboardButton("Undo", callback_data=f"{prefix}:{card}:undo")])
    if group is not None:
        link = create_deep_linked_url(username, f"p_{card}_{-group}")
        rows.append([InlineKeyboardButton("View results privately", url=link)])
        rows.append([InlineKeyboardButton("ⓘ Voting shares your name with voters", callback_data="pickprivacy")])
    return InlineKeyboardMarkup(rows)


async def private_group(bot, chat_id, store, owner):
    chat = await bot.get_chat(chat_id)
    return (chat.id == chat_id and chat.type in ("group", "supergroup") and not chat.username
            and not chat.active_usernames and (not chat.linked_chat_id or chat.type == "supergroup")
            and chat.linked_chat_id == store.pinned_channel(bot.id, owner, chat_id))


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


async def send_native_poll(store, target, game, image, question, description, first, second):
    """One explicit approved send; the existing long poller handles subsequent answers."""
    owner = int(os.environ["LIVE_BET_USER_ID"])
    expected = os.environ["LIVE_BET_BOT_USERNAME"].strip().lstrip("@").lower()
    if not (0 < len(question.strip()) <= 300 and 0 < len(description.strip()) <= 1024
            and all(0 < len(v.strip()) <= 100 for v in (first, second)) and first.strip() != second.strip()):
        raise ValueError("Expected a question, description and two distinct Telegram poll options.")
    data = Path(image).read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Expected a PNG practice card.")
    async with Bot(configured_token(expected)) as bot:
        if bot.username.lower() != expected or not store.group_allowed(bot.id, owner, target):
            raise ValueError("Dedicated bot or authorized group mismatch; nothing sent.")
        if not await private_group(bot, target, store, owner):
            raise ValueError("Group no longer eligible; nothing sent.")
        options = [first, second]
        store.reserve_native_poll(bot.id, owner, target, game, hashlib.sha256(data).hexdigest(), options)
        msg = await bot.send_poll(chat_id=target, question=question, options=options, description=description,
                                  media=InputMediaPhoto(InputFile(data, filename="halftime.png", attach=True)),
                                  type="regular", is_anonymous=False, allows_multiple_answers=False,
                                  allows_revoting=True, allow_adding_options=False, shuffle_options=False,
                                  protect_content=True)
        poll = msg.poll
        if (msg.chat.id != target or not poll or poll.is_anonymous or poll.allows_multiple_answers
                or not poll.allows_revoting or poll.media is None or [o.text for o in poll.options] != options):
            raise ValueError("Unexpected native poll receipt; check the chat, do not resend.")
        store.confirm_native_poll(bot.id, target, game, msg.message_id, poll.id)
        print(f"Native poll delivered and registered (message {msg.message_id}).")


async def edit_photo_keyboard(edit, markup, **kwargs):
    try:
        await edit(reply_markup=markup, **kwargs)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def refresh_group_card(store, bot, owner, chat, game):
    card, message, options = store.group_post(bot.id, owner, chat, game)
    if not await private_group(bot, chat, store, owner):
        raise ValueError("The destination is not a private group.")
    markup = photo_keyboard(card, options, group=chat, username=bot.username)
    await edit_photo_keyboard(bot.edit_message_reply_markup, markup, chat_id=chat, message_id=message)


async def private_results(update, context, store, owner, card, group):
    msg, chat, actor = update.effective_message, update.effective_chat, update.effective_user
    if not (chat and actor and not actor.is_bot and chat.type == "private" and chat.id == actor.id):
        return
    denied = "Vote on that card in its private group before opening the picker list."
    if not store.group_allowed(context.bot.id, owner, group):
        await msg.reply_text(denied)
        return
    try:
        private = await private_group(context.bot, group, store, owner)
        member = await context.bot.get_chat_member(group, actor.id) if private else None
    except TelegramError:
        await msg.reply_text("Couldn’t verify group membership. No results shown.")
        return
    if not member or not (member.status in ("member", "creator", "administrator")
                          or (member.status == "restricted" and member.is_member)):
        await msg.reply_text(denied)
        return
    roster = store.voter_roster(context.bot.id, owner, card, group, actor.id)
    if roster is None:
        await msg.reply_text(denied)
        return
    game, sides = roster
    lines = [f"Halftime picks · {game}"]
    for label, names in sides:
        lines.extend(["", f"{label} · {len(names)} {'pick' if len(names) == 1 else 'picks'}"])
        lines.extend(names or ["No picks yet"])
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) > 1900:  # also fits Telegram's limit with non-BMP names
            await msg.reply_text(chunk.rstrip(), protect_content=True)
            chunk = ""
        chunk += line + "\n"
    await msg.reply_text(chunk.rstrip(), protect_content=True)


def configured_app(store, send_practice=None, refresh_group=None):
    user = int(os.environ["LIVE_BET_USER_ID"])
    if user <= 0:
        raise ValueError("LIVE_BET_USER_ID must be a positive private user ID")
    expected = os.environ["LIVE_BET_BOT_USERNAME"].strip().lstrip("@").lower()
    token = configured_token(expected)
    if not expected:
        raise ValueError("set the expected bot username")

    async def verify(app):
        if app.bot.username.lower() != expected:
            raise RuntimeError("Telegram username does not match the configured practice bot")
        try:
            commands = await app.bot.get_my_commands()
            if not any(c.command == "halftime" for c in commands):
                await app.bot.set_my_commands(
                    [*commands, BotCommand("halftime", "Choose a game · NBA or NFL first-half card")])
        except TelegramError as exc:
            logging.warning("Could not register Telegram menu; /halftime remains available: %s", type(exc).__name__)
        if send_practice is not None:
            await send_photo_once(store, app.bot, user, *send_practice)
        if refresh_group is not None:
            try:
                await refresh_group_card(store, app.bot, user, *refresh_group)
            except (ValueError, TelegramError) as exc:
                logging.warning("Group keyboard refresh not confirmed: %s; continuing polling.", exc)
            else:
                print("Existing group keyboard refreshed; no new photo sent.", flush=True)

    async def picker_allowed(update, context):
        if allowed(update, user):
            return True
        chat, actor = update.effective_chat, update.effective_user
        return bool(chat and chat.type in ("group", "supergroup") and actor and not actor.is_bot
                    and store.group_allowed(context.bot.id, user, chat.id)
                    and await private_group(context.bot, chat.id, store, user))

    async def menu(message):
        games, warnings = await asyncio.to_thread(live_games)
        rows = [[InlineKeyboardButton(g.label, callback_data=f"games:{g.sport}:{g.event}")] for g in games]
        rows.append([InlineKeyboardButton("Refresh games", callback_data="games:list")])
        text = ("Choose an in-progress game for its first-half card." if games
                else "No in-progress games found on the available scoreboards.")
        await message.reply_text("\n".join([text, *warnings]), reply_markup=InlineKeyboardMarkup(rows))

    pending_cards = set()

    async def deliver_card(update, context, sport, event):
        msg = update.effective_message
        try:
            image, caption = await asyncio.to_thread(first_half_card, sport, event, store.path.parent / "first-half-cache")
        except NotPlaying:
            if await picker_allowed(update, context):
                await msg.reply_text("That game is no longer in progress.")
                await menu(msg)
            return
        except FEED_ERRORS as exc:
            logging.warning("First-half card %s %s: %s", sport, event, exc)
            if await picker_allowed(update, context):
                await msg.reply_text("ESPN’s first-half data could not be verified. Try again shortly.",
                                     reply_markup=CHOOSE_GAME)
            return
        if await picker_allowed(update, context):
            await msg.reply_photo(image, caption=caption, reply_markup=CHOOSE_GAME)

    async def picker_callback(update, context):
        q = update.callback_query
        if not await picker_allowed(update, context):
            await q.answer("This game picker is not enabled in this chat.")
            return
        if q.data == "games:list":
            await q.answer()
            await menu(update.effective_message)
            return
        _, sport, event = q.data.split(":")
        key = (update.effective_chat.id, sport, event)
        if key in pending_cards or len(pending_cards) >= 3:
            await q.answer("A card is being prepared. Please wait a moment.")
            return
        await q.answer("Preparing the first-half card…")
        pending_cards.add(key)

        async def work():
            try:
                await deliver_card(update, context, sport, event)
            finally:
                pending_cards.discard(key)

        context.application.create_task(work(), update=update)

    async def picker_command(update, context):
        if await picker_allowed(update, context):
            await menu(update.effective_message)

    async def command(update, context):
        msg = update.effective_message
        cmd = msg.text.split()[0].split("@")[0][1:].lower()
        if cmd == "start" and context.args:
            link = re.fullmatch(r"p_([1-9][0-9]{0,17})_([1-9][0-9]{0,17})", context.args[0])
            if link:
                await private_results(update, context, store, user, int(link[1]), -int(link[2]))
                return
        if not allowed(update, user):
            if cmd in {"start", "help"} and await picker_allowed(update, context):
                await msg.reply_text("First-half cards for NBA and NFL games in progress.", reply_markup=CHOOSE_GAME)
            return
        if cmd in {"start", "help"}:
            await msg.reply_text("Halftime practice only; no wagers.\n/live — fresh halftime cards\n"
                                 "/replay — completed games, scores hidden until you pick\n"
                                 "/results — your last ten graded choices\n"
                                 "To share a two-option photo: authorize a private group with /allowgroup, "
                                 "then reply here to the photo with /sharepractice GROUP_ID SPORT:EVENT_ID.",
                                 reply_markup=CHOOSE_GAME)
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

    async def group_command(update, context):
        chat, actor, msg = update.effective_chat, update.effective_user, update.message
        if not (msg and actor and actor.id == user and not msg.sender_chat and chat.type in ("group", "supergroup")):
            return
        enable = msg.text.split()[0].split("@")[0].lower() == "/allowgroup"
        if enable and not await private_group(context.bot, chat.id, store, user):
            return
        store.set_group(context.bot.id, user, chat.id, enabled=enable)
        await msg.reply_text(
            f"Practice cards enabled here. Group ID: {chat.id}.\n"
            "Tapping an option records your Telegram user ID, this chat, game, choice and time. "
            "The group sees no totals or names. Other voters on this card can view your name and pick "
            "privately. Undo clears your pick and private-results access here."
            if enable else "Practice cards disabled here."
        )

    async def share_command(update, context):
        if not allowed(update, user) or not update.message:
            return
        msg = update.message
        photo = msg.reply_to_message
        if (len(context.args) != 2 or not photo or not photo.photo or not photo.from_user
                or photo.from_user.id != context.bot.id or photo.chat_id != user):
            await msg.reply_text("Reply to the original practice photo with /sharepractice GROUP_ID SPORT:EVENT_ID.")
            return
        try:
            try:
                target = int(context.args[0])
            except ValueError:
                raise ValueError("Use the numeric group ID shown by /allowgroup.") from None
            if not store.group_allowed(context.bot.id, user, target):
                raise ValueError("Authorize this private group with /allowgroup first.")
            if not await private_group(context.bot, target, store, user):
                raise ValueError("The destination is not a private group.")
            card, options = store.reserve_group_post(context.bot.id, user, photo.message_id, target, context.args[1])
        except ValueError as exc:
            await msg.reply_text(str(exc))
            return
        sent = await context.bot.send_photo(chat_id=target, photo=photo.photo[-1].file_id, caption=photo.caption,
                                            reply_markup=photo_keyboard(card, options, group=target, username=expected))
        store.confirm_group_post(card, target, sent.message_id)
        await msg.reply_text("Practice photo sent to the authorized group.")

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
        chat, actor = update.effective_chat, update.effective_user
        group = bool(chat and chat.type in ("group", "supergroup"))
        if group:
            if (not actor or actor.is_bot or not store.group_allowed(context.bot.id, user, chat.id)
                    or not await private_group(context.bot, chat.id, store, user)):
                return
        elif not allowed(update, user):
            return
        query = update.callback_query
        prefix, card_id, action = query.data.split(":")
        if prefix == "vote" and not group:
            return
        selected = None if action == "undo" else int(action)
        try:
            # Only the new group keyboard discloses name sharing. Never
            # backfill legacy ballots from Telegram profiles on a roster read.
            name = " ".join(actor.full_name.split()) if group and prefix == "vote" and selected else None
            options = store.choose_photo(int(card_id), context.bot.id, actor.id, query.message.message_id,
                                         selected, chat=chat.id, display_name=name)
        except ValueError as exc:
            await query.answer(str(exc), show_alert=not group)
            return
        if group:
            await query.answer("Pick saved." if selected else "Your pick is cleared.")
            if prefix == "photo":
                markup = photo_keyboard(int(card_id), options, group=chat.id, username=expected)
                await edit_photo_keyboard(query.edit_message_reply_markup, markup)
        else:
            await query.answer()
            markup = photo_keyboard(int(card_id), options, selected)
            if query.message.reply_markup != markup:
                await edit_photo_keyboard(query.edit_message_reply_markup, markup)

    app = Application.builder().token(token).post_init(verify).build()
    app.add_handler(CommandHandler(["start", "help", "live", "replay", "results"], command))
    app.add_handler(CommandHandler("halftime", picker_command))
    app.add_handler(CommandHandler(["allowgroup", "disallowgroup"], group_command))
    app.add_handler(CommandHandler("sharepractice", share_command))
    app.add_handler(CallbackQueryHandler(callback, pattern=r"^(?:open:(?:live|replay):\d+|pick:(?:live|replay):\d+:(?:-1|[0-7]))$"))
    app.add_handler(CallbackQueryHandler(picker_callback, pattern=r"^games:(?:list|(?:nba|nfl):[0-9]{1,18})$"))
    async def privacy_info(update, context):
        await update.callback_query.answer("Only members who voted on this card can open names and counts "
                                           "in their bot DM. Undo removes your entry.", show_alert=True)

    async def poll_answer(update, context):
        answer = update.poll_answer
        chat = store.native_poll_chat(context.bot.id, user, answer.poll_id)
        if chat is None or not await private_group(context.bot, chat, store, user):
            return
        if answer.voter_chat is not None:
            kind, actor_id, name = "chat", answer.voter_chat.id, answer.voter_chat.title or ""
        elif answer.user is not None:
            kind, actor_id, name = "user", answer.user.id, answer.user.full_name
        else:
            logging.warning("Ignoring native poll answer without a voter identity.")
            return
        store.record_poll_answer(context.bot.id, user, answer.poll_id, update.update_id,
                                 kind, actor_id, name, answer.option_ids)

    app.add_handler(PollAnswerHandler(poll_answer))
    app.add_handler(CallbackQueryHandler(photo_callback, pattern=r"^(?:photo|vote):[1-9]\d*:(?:1|2|undo)$"))
    app.add_handler(CallbackQueryHandler(privacy_info, pattern="^pickprivacy$"))
    return app


def run(store, send_practice=None, refresh_group=None):
    configured_app(store, send_practice, refresh_group).run_polling(allowed_updates=ALLOWED_UPDATES)

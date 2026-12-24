import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Chat, PollAnswer, Update, User
from telegram.error import TimedOut
from telegram.ext import CallbackQueryHandler, PollAnswerHandler

from live_bet import bot as mod
from live_bet.game_picker import PollText
from live_bet.store import Store


def test_native_answer_history_switch_retract_and_chat_identity(tmp_path, monkeypatch):
    path = tmp_path / "native.db"
    store = Store(path)
    for k, v in dict(LIVE_BET_USER_ID="7", LIVE_BET_BOT_TOKEN="123:unit",
                     LIVE_BET_BOT_USERNAME="unused_bot").items():
        monkeypatch.setenv(k, v)
    app = mod.configured_app(store)
    handler = next(h for h in app.handlers[0] if isinstance(h, PollAnswerHandler))
    assert Update.POLL_ANSWER in mod.ALLOWED_UPDATES
    chat = NS(id=-20, type="supergroup", username=None, active_usernames=(), linked_chat_id=None)
    ctx = NS(bot=NS(id=3, get_chat=AsyncMock(return_value=chat)))
    for group, poll in [(-20, "native1"), (-30, "native2")]:
        store.set_group(3, 7, group, enabled=True)
        store.reserve_native_poll(3, 7, group, "nba:123", "digest", ["Away -3", "Home +3"])
        store.confirm_native_poll(3, group, "nba:123", 11, poll)
    u = User(8, "First", False)
    channel = Chat(-88, "channel", title="Channel identity")

    def tap(n, pick, poll="native1", actor=u):
        ids = [] if pick is None else [pick]
        answer = PollAnswer(poll, ids, user=actor if isinstance(actor, User) else None,
                            voter_chat=actor if isinstance(actor, Chat) else None,
                            option_persistent_ids=[str(i) for i in ids])
        update = Update(n, poll_answer=answer)
        assert handler.check_update(update)
        asyncio.run(handler.callback(update, ctx))

    tap(1, 0, "not-our-poll")
    ctx.bot.get_chat.assert_not_awaited()
    tap(2, 0)
    tap(3, 1)
    tap(2, 0)  # duplicate delivery of old choice cannot roll the vote back
    tap(4, 1, actor=channel)
    chat.id = -30
    tap(5, 1, "native2")
    chat.id = -20
    tap(6, None)
    store.set_group(3, 7, -20, enabled=False)
    tap(7, 0)
    store.db.close()
    again = Store(path)
    rows = again.db.execute("""SELECT chat,voter_type,voter_id,display_name,option_id
        FROM native_current_votes ORDER BY chat""").fetchall()
    assert [tuple(r) for r in rows] == [
        (-30, "user", 8, "First", 1), (-20, "chat", -88, "Channel identity", 1)]
    assert [r[0] for r in again.db.execute(
        "SELECT option_id FROM native_poll_events ORDER BY id")] == [0, 1, 1, 1, None]
    assert not again.db.execute("SELECT 1 FROM practice_ballots").fetchone()


def test_sender_registers_receipt_and_stops_duplicate_send(tmp_path, monkeypatch):
    store = Store(tmp_path / "native.db")
    file = tmp_path / "preview.png"
    file.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
    chat = NS(id=-20, type="group", username=None, active_usernames=(), linked_chat_id=None)
    opts = ["Away -3", "Home +3"]
    poll = NS(id="native", is_anonymous=False, allows_multiple_answers=False, allows_revoting=True,
              media=object(), question="Which side?", description="Visible practice vote.",
              options=[NS(text=o) for o in opts])
    b = NS(id=3, username="example_bot", get_chat=AsyncMock(return_value=chat),
           send_poll=AsyncMock(return_value=NS(chat=chat, message_id=42, poll=poll)))
    cm = MagicMock()
    cm.__aenter__.return_value = b
    monkeypatch.setattr(mod, "Bot", lambda _: cm)
    monkeypatch.setattr(mod, "configured_token", lambda _: "test")
    monkeypatch.setenv("LIVE_BET_USER_ID", "7")
    monkeypatch.setenv("LIVE_BET_BOT_USERNAME", "example_bot")
    args = (store, -20, "nba:123", file, "Which side?", "Visible practice vote.", *opts)
    with pytest.raises(ValueError, match="authorized group"):
        asyncio.run(mod.send_native_poll(*args))
    store.set_group(3, 7, -20, enabled=True)
    asyncio.run(mod.send_native_poll(*args))
    assert store.native_poll_chat(3, 7, "native") == -20
    row = store.db.execute("SELECT message,options FROM native_practice_polls").fetchone()
    assert (row["message"], json.loads(row["options"])) == (42, opts)
    params = b.send_poll.await_args.kwargs
    assert params["options"] == opts and not params["is_anonymous"] and params["allows_revoting"]
    with pytest.raises(ValueError, match="already attempted"):
        asyncio.run(mod.send_native_poll(*args))
    b.send_poll.assert_awaited_once()


@pytest.mark.parametrize(
    "timeout,description",
    [(False, "Captured at halftime. Votes visible; practice only."), (True, ""), (False, "")],
)
def test_picker_reviews_same_photo_before_native_poll_and_never_retries(tmp_path, monkeypatch, timeout, description):
    path = tmp_path / "native.db"
    store = Store(path)
    store.authorize_linked_group(3, 7, -20, -90)
    store.configure_picker_target(3, 7, -20, "Discussion")
    poll = PollText(
        "Which full-game spread?",
        description,
        ("Away +3 -110", "Home -3 -115"),
    )
    store.save_picker_poll(3, 7, 9, -20, "nba:123", "digest", "My original card", poll)
    store.db.close()
    store = Store(path)
    response = NS(
        id="native",
        is_anonymous=False,
        allows_multiple_answers=False,
        allows_revoting=True,
        media=object(),
        question=poll.question,
        description=poll.description or None,  # Telegram omits an empty description
        options=[NS(text=o) for o in poll.options],
    )
    group = NS(
        id=-20,
        type="supergroup",
        title="Discussion",
        linked_chat_id=-90,
        username=None,
        active_usernames=(),
    )
    bot = NS(
        id=3,
        get_chat=AsyncMock(return_value=group),
        send_poll=AsyncMock(return_value=NS(chat=group, poll=response, message_id=42)),
    )
    if timeout:
        bot.send_poll.side_effect = TimedOut()
    for k, v in dict(
        LIVE_BET_USER_ID="7", LIVE_BET_BOT_USERNAME="example_bot", LIVE_BET_BOT_TOKEN="123:test"
    ).items():
        monkeypatch.setenv(k, v)
    app = mod.configured_app(store)
    handler = next(
        h.callback
        for h in app.handlers[0]
        if isinstance(h, CallbackQueryHandler) and h.pattern.match("pollshare:review")
    )
    msg = NS(message_id=9, caption="My original card", photo=[NS(file_id="exact-dm-photo")])
    q = NS(message=msg, answer=AsyncMock(), edit_message_caption=AsyncMock())
    dm = NS(type="private", id=7)
    update = NS(callback_query=q, effective_chat=dm, effective_user=NS(id=7))

    def tap(action):
        q.data = f"pollshare:{action}"
        asyncio.run(handler(update, NS(bot=bot)))

    def review():
        tap("review")
        prev = q.edit_message_caption.await_args.kwargs
        assert all(
            text in prev["caption"]
            for text in ("Discussion", poll.question, poll.description, *poll.options)
        )
        assert [k.text for k in prev["reply_markup"].inline_keyboard[0]] == ["Confirm send", "Cancel"]
        assert prev["caption"] == prev["caption"].strip()  # Telegram trims; confirm compares exactly
        msg.caption = prev["caption"]

    tap("confirm")  # forged confirmation / no preview
    update.effective_chat = group
    tap("review")
    update.effective_chat = dm
    update.effective_user.id = 8
    tap("review")
    update.effective_user.id = 7
    msg.message_id = 99
    tap("review")
    msg.message_id = 9
    tap("missing")
    q.edit_message_caption.assert_not_awaited()
    review()
    tap("cancel")
    assert q.edit_message_caption.await_args.kwargs["caption"] == "My original card"
    tap("confirm")
    bot.send_poll.assert_not_awaited()
    review()
    group.title = "Changed destination"
    tap("confirm")
    bot.send_poll.assert_not_awaited()
    group.title = "Discussion"
    review()
    tap("confirm")
    params = bot.send_poll.await_args.kwargs
    assert (params["chat_id"], params["options"], params["media"].media) == (
        -20,
        list(poll.options),
        "exact-dm-photo",
    )
    assert params["question"] == poll.question and params["description"] == (poll.description or None)
    assert not params["is_anonymous"] and params["allows_revoting"]
    row = store.db.execute("SELECT poll_id,message,digest FROM native_practice_polls").fetchone()
    assert tuple(row) == ((None, None, "digest") if timeout else ("native", 42, "digest"))
    # A late old callback or re-opened review cannot send again, even after a timeout.
    tap("confirm")
    review()
    tap("confirm")
    bot.send_poll.assert_awaited_once()
    store.set_group(3, 7, -20, enabled=False)
    assert store.picker_target(3, 7) is None
    with pytest.raises(ValueError, match="No shareable card"):
        store.picker_poll(3, 7, 9)

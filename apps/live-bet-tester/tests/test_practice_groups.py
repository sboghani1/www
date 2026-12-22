import asyncio
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from live_bet.bot import configured_app
from live_bet.store import Store


def test_old_dm_pick_migrates_and_stays_separate_in_each_group(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE practice_photos (id INTEGER PRIMARY KEY,bot INTEGER,user INTEGER,
              digest TEXT,options TEXT,message INTEGER,choice INTEGER,UNIQUE(bot,user,digest));
            INSERT INTO practice_photos VALUES (1,3,7,'img','["Away","Home"]',4,2);
        """)
    store = Store(path)
    for chat in (-10, -20):
        store.set_group(3, 7, chat, enabled=True)
        assert store.reserve_group_post(3, 7, 4, chat, "nfl:123") == (1, ["Away", "Home"])
        store.confirm_group_post(1, chat, 4)  # message IDs can coincide across chats
    def picks():
        return {(r["chat"], r["user"]): r["choice"] for r in store.db.execute(
            "SELECT * FROM practice_ballots WHERE game='nfl:123'")}
    for chat, user, choice in [(-10, 7, 1), (-10, 9, 2), (-20, 7, 2), (-20, 9, 1), (-10, 7, 2)]:
        store.choose_photo(1, 3, user, 4, choice, chat=chat)
    store.choose_photo(1, 3, 7, 4, None, chat=-10)
    assert picks() == {(7, 7): 2, (-10, 9): 2, (-20, 7): 2, (-20, 9): 1}
    with pytest.raises(ValueError, match="already attempted"):
        store.reserve_group_post(3, 7, 4, -10, "nfl:123")
    with pytest.raises(ValueError, match="different game"):
        store.reserve_group_post(3, 7, 4, -10, "nfl:456")
    for bot, user, chat, msg in [(3, 9, 7, 4), (3, 9, -10, 5), (3, 9, -30, 4), (8, 7, -10, 4)]:
        with pytest.raises(ValueError, match="unavailable"):
            store.choose_photo(1, bot, user, msg, 1, chat=chat)
    store.set_group(3, 7, -20, enabled=False)
    with pytest.raises(ValueError, match="unavailable"):
        store.choose_photo(1, 3, 9, 4, None, chat=-20)
    store.choose_photo(1, 3, 7, 4, None)
    store.db.close()
    store = Store(path)
    assert picks() == {(-10, 9): 2, (-20, 7): 2, (-20, 9): 1}


def test_owner_enables_private_group_and_shares_without_exposing_votes(tmp_path, monkeypatch):
    store = Store(tmp_path / "groups.db")
    for k, v in dict(LIVE_BET_USER_ID="7", LIVE_BET_BOT_TOKEN="123:unused",
                     LIVE_BET_BOT_USERNAME="unused_bot").items():
        monkeypatch.setenv(k, v)
    app = configured_app(store)
    handlers = app.handlers[0]
    def command(name):
        return next(h.callback for h in handlers if name in getattr(h, "commands", ()))
    tap = next(h.callback for h in handlers if getattr(h, "pattern", None) and h.pattern.match("photo:1:1"))
    card = store.reserve_photo(3, 7, "digest", ("Away", "Home"))
    store.confirm_photo(card, 4)
    group = NS(id=-20, type="supergroup", username=None, active_usernames=(), linked_chat_id=None)
    bot = NS(id=3, get_chat=AsyncMock(return_value=group),
             send_photo=AsyncMock(return_value=NS(message_id=6)))
    ctx = NS(bot=bot, args=[])
    actor = NS(id=9, is_bot=False)
    msg = NS(text="/allowgroup@unused_bot", sender_chat=None, reply_text=AsyncMock())
    u = NS(effective_chat=group, effective_user=actor, message=msg)
    asyncio.run(command("allowgroup")(u, ctx))
    msg.reply_text.assert_not_awaited()
    actor.id = 7
    group.username = "public"
    asyncio.run(command("allowgroup")(u, ctx))
    assert not store.group_allowed(3, 7, -20)
    group.username = None
    asyncio.run(command("allowgroup")(u, ctx))
    assert store.group_allowed(3, 7, -20)
    bot.send_photo.assert_not_awaited()

    dm = NS(type="private", id=7)
    u.effective_chat = dm
    msg.reply_to_message = NS(chat_id=7, from_user=NS(id=3), message_id=4,
                              photo=[NS(file_id="existing-file")], caption="Practice only.")
    ctx.args = ["-20", "nfl:123"]
    asyncio.run(command("sharepractice")(u, ctx))
    sent = bot.send_photo.call_args.kwargs
    assert (sent["chat_id"], sent["photo"], sent["caption"]) == (-20, "existing-file", "Practice only.")
    key = sent["reply_markup"].inline_keyboard[1][0]
    q = NS(data=key.callback_data, message=NS(message_id=6), answer=AsyncMock(),
           edit_message_reply_markup=AsyncMock())
    u.callback_query, u.effective_chat, actor.id = q, group, 9
    asyncio.run(tap(u, ctx))
    q.answer.assert_awaited_once_with("Your pick here: Home", show_alert=True)
    q.edit_message_reply_markup.assert_not_awaited()
    q.data = f"photo:{card}:undo"
    group.active_usernames = ("now_public",)
    asyncio.run(tap(u, ctx))
    assert q.answer.await_count == 1
    group.active_usernames = ()
    asyncio.run(tap(u, ctx))
    q.answer.assert_awaited_with("Your pick here is cleared.", show_alert=True)
    actor.id = 7
    msg.text = "/disallowgroup"
    asyncio.run(command("disallowgroup")(u, ctx))
    assert not store.group_allowed(3, 7, -20)
    bot.send_photo.assert_awaited_once()

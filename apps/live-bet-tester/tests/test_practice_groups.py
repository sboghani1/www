import asyncio
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden

from live_bet.bot import configured_app, private_group, private_results, refresh_group_card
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


def test_owner_shares_blind_group_card_with_voter_only_results(tmp_path, monkeypatch):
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
    bot = NS(id=3, username="unused_bot", get_chat=AsyncMock(return_value=group),
             get_chat_member=AsyncMock(return_value=NS(status="member")),
             send_photo=AsyncMock(return_value=NS(message_id=6)))
    ctx = NS(bot=bot, args=[])
    actor = NS(id=9, is_bot=False, full_name="Alex Example")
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
    rows = sent["reply_markup"].inline_keyboard
    assert [r[0].text for r in rows[:3]] == ["Away", "Home", "Undo"]
    assert rows[3][0].url == "https://t.me/unused_bot?start=p_1_20"
    assert "shares your name" in rows[4][0].text
    key = rows[1][0]
    q = NS(data=key.callback_data, message=NS(message_id=6), answer=AsyncMock(),
           edit_message_reply_markup=AsyncMock())
    u.callback_query, u.effective_chat, actor.id = q, group, 9
    store.choose_photo(card, 3, 7, 4, 1)
    asyncio.run(tap(u, ctx))
    q.answer.assert_awaited_once_with("Pick saved.")
    q.edit_message_reply_markup.assert_not_awaited()
    # A tap on an old, count-only keyboard stays anonymous and replaces
    # the old group markup before a later tap can share a display name.
    actor.id = 10
    q.data = f"photo:{card}:1"
    asyncio.run(tap(u, ctx))
    assert q.edit_message_reply_markup.await_args.kwargs["reply_markup"] == sent["reply_markup"]
    msg.text, ctx.args, u.effective_message = "/start p_1_20", ["p_1_20"], msg
    msg.reply_text.reset_mock()
    asyncio.run(command("start")(u, ctx))
    msg.reply_text.assert_not_awaited()  # deep link text in the group must not reveal anything
    u.effective_chat, actor.id = NS(type="private", id=7), 7
    asyncio.run(command("start")(u, ctx))
    assert "before opening" in msg.reply_text.await_args.args[0]  # owner's DM vote is not a group vote
    u.effective_chat, actor.id = NS(type="private", id=9), 9
    asyncio.run(command("start")(u, ctx))
    private = msg.reply_text.await_args
    assert private.kwargs["protect_content"] and private.args[0] == (
        "Halftime picks · nfl:123\n\nAway · 1 pick\nAnonymous picker\n\nHome · 1 pick\nAlex Example (you)")
    u.effective_chat = group
    actor.full_name = "Alex New"
    q.data = f"vote:{card}:1"
    asyncio.run(tap(u, ctx))
    assert store.voter_roster(3, 7, card, group.id, 9)[1] == [
        ("Away", ["Anonymous picker", "Alex New (you)"]), ("Home", [])]
    q.data = f"vote:{card}:undo"
    group.active_usernames = ("now_public",)
    seen = q.answer.await_count
    asyncio.run(tap(u, ctx))
    assert q.answer.await_count == seen
    group.active_usernames = ()
    asyncio.run(tap(u, ctx))
    assert store.voter_roster(3, 7, card, group.id, 9) is None
    assert store.voter_roster(3, 7, card, group.id, 10)[1] == [
        ("Away", ["Anonymous picker (you)"]), ("Home", [])]
    actor.id = 7
    msg.text = "/disallowgroup"
    asyncio.run(command("disallowgroup")(u, ctx))
    assert not store.group_allowed(3, 7, -20)
    bot.send_photo.assert_awaited_once()


def test_refresh_only_requested_existing_private_group_keyboard(tmp_path):
    store = Store(tmp_path / "test.db")
    card = store.reserve_photo(3, 7, "digest", ("Away", "Home"))
    store.confirm_photo(card, 4)
    for chat in (-10, -20):
        store.set_group(3, 7, chat, enabled=True)
        store.reserve_group_post(3, 7, 4, chat, "nfl:123")
        store.confirm_group_post(card, chat, 6)
        store.choose_photo(card, 3, 7, 6, 1 if chat == -10 else 2, chat=chat)
    store.choose_photo(card, 3, 7, 4, 1)
    group = NS(id=-20, type="group", username=None, active_usernames=(), linked_chat_id=None)
    bot = NS(id=3, username="unused_bot", get_chat=AsyncMock(return_value=group), edit_message_reply_markup=AsyncMock())
    asyncio.run(refresh_group_card(store, bot, 7, -20, "nfl:123"))
    kw = bot.edit_message_reply_markup.await_args.kwargs
    assert (kw["chat_id"], kw["message_id"]) == (-20, 6)
    rows = kw["reply_markup"].inline_keyboard
    assert [row[0].text for row in rows[:3]] == ["Away", "Home", "Undo"]
    assert rows[3][0].url.endswith("start=p_1_20")
    store.set_group(3, 7, -20, enabled=False)
    with pytest.raises(ValueError, match="authorized group"):
        asyncio.run(refresh_group_card(store, bot, 7, -20, "nfl:123"))
    bot.edit_message_reply_markup.assert_awaited_once()


def test_private_link_fails_closed_across_cards_chats_and_membership(tmp_path):
    store = Store(tmp_path / "gate.db")
    for msg, game in [(4, "nfl:123"), (5, "nfl:456")]:
        card = store.reserve_photo(3, 7, str(msg), ("A", "B"))
        store.confirm_photo(card, msg)
        for chat in [-10, -20]:
            store.set_group(3, 7, chat, enabled=True)
            store.reserve_group_post(3, 7, msg, chat, game)
            store.confirm_group_post(card, chat, msg+10)
    store.choose_photo(1, 3, 8, 14, 2, chat=-20, display_name="Jordan")
    assert store.voter_roster(3, 7, 1, -10, 8) is None
    assert store.voter_roster(3, 7, 2, -20, 8) is None
    assert store.voter_roster(3, 7, 1, -20, 7) is None
    msg = NS(reply_text=AsyncMock())
    u = NS(effective_chat=NS(id=8, type="private"), effective_user=NS(id=8, is_bot=False), effective_message=msg)
    group = NS(id=-20, type="group", username=None, active_usernames=(), linked_chat_id=None)
    bot = NS(id=3, get_chat=AsyncMock(return_value=group), get_chat_member=AsyncMock())
    ctx = NS(bot=bot)
    for status in ("left", "kicked", "restricted"):
        bot.get_chat_member.return_value = NS(status=status, is_member=False)
        asyncio.run(private_results(u, ctx, store, 7, 1, -20))
        assert "before opening" in msg.reply_text.await_args.args[0]
    bot.get_chat_member.side_effect = Forbidden("cannot verify")
    asyncio.run(private_results(u, ctx, store, 7, 1, -20))
    assert "No results shown" in msg.reply_text.await_args.args[0]
    store.set_group(3, 7, -20, enabled=False)
    assert store.voter_roster(3, 7, 1, -20, 8) is None


def test_one_explicit_linked_discussion_group_only(tmp_path):
    path = tmp_path / "linked.db"
    store = Store(path)
    g = NS(id=-20, type="supergroup", username=None, active_usernames=(), linked_chat_id=-90)
    bot = NS(id=3, get_chat=AsyncMock(return_value=g))
    def eligible(owner=7):
        return asyncio.run(private_group(bot, g.id, store, owner))
    assert not eligible()
    store.authorize_linked_group(3, 7, -20, -90)
    store.db.close()
    store = Store(path)
    assert eligible() and store.group_allowed(3, 7, -20) and not eligible(owner=8)
    with pytest.raises(ValueError, match="different group/channel"):
        store.authorize_linked_group(3, 7, -30, -90)
    assert not store.group_allowed(3, 7, -30)
    for changes in ({"id": -30}, {"type": "channel", "id": -90}, {"linked_chat_id": -91},
                    {"linked_chat_id": None}, {"username": "public"}, {"active_usernames": ("public",)}):
        vals = vars(g).copy()
        vars(g).update(changes)
        assert not eligible()
        vars(g).update(vals)
    store.set_group(3, 7, -20, enabled=False)
    store.set_group(3, 7, -20, enabled=True)
    assert not eligible()

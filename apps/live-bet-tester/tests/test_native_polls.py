import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Chat, PollAnswer, Update, User
from telegram.ext import PollAnswerHandler

from live_bet import bot as mod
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
              media=object(), options=[NS(text=o) for o in opts])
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

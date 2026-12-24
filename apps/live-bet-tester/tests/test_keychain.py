import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from live_bet import keychain


def test_enroll_once_then_restart_without_prompt(monkeypatch):
    items = {}
    prompt = Mock(return_value="123:unit_test_value")
    verify = AsyncMock()
    monkeypatch.setattr(keychain, "read_token", items.get)
    monkeypatch.setattr(keychain, "save_token", lambda k, v, *, replace: items.update({k: v}))
    monkeypatch.setattr(keychain, "verify_token", verify)
    monkeypatch.setattr(keychain.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(keychain.getpass, "getpass", prompt)
    monkeypatch.setattr(keychain.sys, "platform", "darwin")
    monkeypatch.delenv("LIVE_BET_BOT_TOKEN", raising=False)
    asyncio.run(keychain.enroll("@Example_Bot"))
    asyncio.run(keychain.enroll("example_bot"))
    assert keychain.configured_token("example_bot") == "123:unit_test_value"
    prompt.assert_called_once()
    verify.assert_awaited_once_with("example_bot", "123:unit_test_value")


def test_failed_rotation_preserves_entry(monkeypatch):
    save = Mock()
    monkeypatch.setattr(keychain, "read_token", lambda k: "existing")
    monkeypatch.setattr(keychain, "save_token", save)
    monkeypatch.setattr(keychain.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(keychain.getpass, "getpass", lambda prompt: "123:test")
    monkeypatch.setattr(keychain, "verify_token", AsyncMock(side_effect=ValueError("Wrong bot")))
    with pytest.raises(ValueError, match="Wrong bot"):
        asyncio.run(keychain.enroll("example_bot", replace=True))
    save.assert_not_called()

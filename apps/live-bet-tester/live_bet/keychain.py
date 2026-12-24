"""The dedicated bot's generic password in the current user's macOS login Keychain."""
import ctypes as C
import getpass
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path

from telegram import Bot
from telegram.error import TelegramError

SERVICE = b"live-bet-tester"
ITEM_NOT_FOUND = -25300


def account(username):
    name = username.strip().lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{3,32}", name):
        raise ValueError("Expected the dedicated Telegram bot username.")
    return name


def check(status):
    if status:
        raise ValueError(f"Login Keychain returned OSStatus {status}. Check its lock and access settings.")


@contextmanager
def login_keychain():
    if sys.platform != "darwin":
        raise ValueError("Login Keychain is available only on macOS.")
    security = C.CDLL("/System/Library/Frameworks/Security.framework/Security")
    cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ref = C.c_void_p
    out = C.POINTER(ref)
    u32 = C.c_uint32
    for name, types in {
        "SecKeychainOpen": [C.c_char_p, out],
        "SecKeychainFindGenericPassword": [ref, u32, C.c_char_p, u32, C.c_char_p, C.POINTER(u32), out, out],
        "SecKeychainAddGenericPassword": [ref, u32, C.c_char_p, u32, C.c_char_p, u32, C.c_char_p, out],
        "SecKeychainItemModifyAttributesAndData": [ref, ref, u32, C.c_char_p],
        "SecKeychainItemFreeContent": [ref, ref],
    }.items():
        fn = getattr(security, name)
        fn.argtypes, fn.restype = types, C.c_int32
    cf.CFRelease.argtypes, cf.CFRelease.restype = [ref], None
    keychain = ref()
    check(security.SecKeychainOpen(os.fsencode(Path.home() / "Library/Keychains/login.keychain-db"),
                                   C.byref(keychain)))
    try:
        yield security, keychain, cf.CFRelease
    finally:
        cf.CFRelease(keychain)


def read_token(username):
    name = account(username).encode()
    with login_keychain() as (s, chain, _):
        length, data = C.c_uint32(), C.c_void_p()
        status = s.SecKeychainFindGenericPassword(chain, len(SERVICE), SERVICE, len(name), name,
                                                  C.byref(length), C.byref(data), None)
        if status == ITEM_NOT_FOUND:
            return None
        check(status)
        try:
            token = C.string_at(data, length.value).decode("ascii").strip()
            if not token:
                raise ValueError("Empty Keychain entry. Run keychain-setup with --replace.")
            return token
        finally:
            s.SecKeychainItemFreeContent(None, data)


def save_token(username, token, *, replace):
    name, secret = account(username).encode(), token.encode("ascii")
    with login_keychain() as (s, chain, release):
        if replace:
            item = C.c_void_p()
            status = s.SecKeychainFindGenericPassword(chain, len(SERVICE), SERVICE, len(name), name,
                                                      None, None, C.byref(item))
            if status != ITEM_NOT_FOUND:
                check(status)
                try:
                    check(s.SecKeychainItemModifyAttributesAndData(item, None, len(secret), secret))
                finally:
                    release(item)
                return
        check(s.SecKeychainAddGenericPassword(chain, len(SERVICE), SERVICE, len(name), name,
                                              len(secret), secret, None))


async def verify_token(username, token):
    from httpx import HTTPError
    try:
        async with Bot(token) as bot:
            if bot.username.lower() != username:
                raise ValueError("Token belongs to another bot. Nothing saved.")
    except (TelegramError, HTTPError) as exc:
        raise ValueError(f"Telegram verification failed ({type(exc).__name__}). Nothing saved.") from None


async def enroll(username, replace=False):
    username = account(username)
    if not replace and read_token(username) is not None:
        print(f"@{username} already has a login Keychain entry. No token entry needed.")
        return
    if not sys.stdin.isatty():
        raise ValueError("Use an interactive terminal for one-time enrollment.")
    # Do not permit getpass's fallback to an echoing input stream.
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        token = getpass.getpass("Replacement bot token (hidden; saved once to login Keychain): ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Invalid bot token format. Nothing saved.")
    await verify_token(username, token)
    save_token(username, token, replace=replace)
    if read_token(username) != token:
        raise ValueError("Keychain write could not be confirmed; existing bot not restarted.")
    print(f"Verified @{username} and saved it in login Keychain. No token was printed.")


def configured_token(username):
    token = os.environ.get("LIVE_BET_BOT_TOKEN", "").strip()
    if not token and sys.platform == "darwin":
        token = read_token(username)
    if not token:
        raise ValueError("No dedicated bot token configured. On macOS, run keychain-setup once.")
    return token

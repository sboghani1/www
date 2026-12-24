import asyncio
import json
from io import BytesIO

import pytest
from PIL import Image, ImageDraw
from telegram import Bot
from telegram.request import BaseRequest

from live_bet import answer_picture as mod
from live_bet import bot as bot_module
from live_bet.first_half import project
from live_bet.store import Store
from test_game_picker import NOW, snapshot


def logo(*colors):
    image = Image.new("RGBA", (300, 200), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    for i, color in enumerate(colors):
        draw.rectangle((40 + 20 * i, 40, 59 + 20 * i, 160), fill=color)
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def corner(data):
    image = Image.open(BytesIO(data))
    assert image.format == "JPEG" and image.size == (mod.SIZE, mod.SIZE)
    return image.getpixel((5, 5))


def near(a, b):
    return all(abs(x - y) < 6 for x, y in zip(a, b))


def test_tile_uses_team_color_unless_logo_would_vanish():
    red = (200, 16, 46)
    assert near(corner(mod.tile(logo("#ffffff"), "#c8102e")), red)
    assert near(corner(mod.tile(logo("#c8102e", "#ffffff"), "#c8102e")), red)
    assert near(corner(mod.tile(logo("#ce1126"), "#c8102e")), (22, 24, 36))


def test_projection_keeps_short_name_and_dark_logo():
    s = snapshot()
    team = s["header"]["competitions"][0]["competitors"][0]["team"]
    good = "https://a.espncdn.com/i/teamlogos/nba/500-dark/x.png"
    team.update(name="Shorts", logos=[
        {"href": "https://a.espncdn.com/light.png", "rel": ["full", "default"]},
        {"href": good, "rel": ["full", "dark"]},
    ])
    away, home = project(s, "nba", "123", NOW).teams
    assert (away.nick, away.logo, home.nick, home.logo) == ("Shorts", good, "", "")
    team["logos"][1]["href"] = "https://elsewhere.example/x.png"
    assert mod.logo_url(team) == ""


def test_pictures_come_from_frozen_card_or_not_at_all(tmp_path, monkeypatch):
    assert mod.answer_pictures(tmp_path, "nba:123") is None
    path = tmp_path / "nba-123-half.json"
    teams = [dict(logo="away", color="#000000"), dict(logo="home", color="#0000ff")]
    path.write_text(json.dumps({"teams": teams}))
    monkeypatch.setattr(mod, "fetch", lambda url: logo("#ffffff"))
    away, home = mod.answer_pictures(tmp_path, "nba:123")
    assert near(corner(away), (0, 0, 0)) and near(corner(home), (0, 0, 255))

    def down(url):
        if url == "home":
            raise TimeoutError("unavailable")
        return logo("#ffffff")

    monkeypatch.setattr(mod, "fetch", down)
    assert mod.answer_pictures(tmp_path, "nba:123") is None
    monkeypatch.setattr(mod, "fetch", lambda url: b"<html>not an image")
    assert mod.answer_pictures(tmp_path, "nba:123") is None
    del teams[0]["logo"]  # card frozen before this version
    path.write_text(json.dumps({"teams": teams}))
    assert mod.answer_pictures(tmp_path, "nba:123") is None


class Wire(BaseRequest):
    """Records what the library would really send."""
    read_timeout = 5

    def __init__(self):
        self.sent = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[1]
        group = {"id": -20, "type": "supergroup", "title": "G", "accent_color_id": 0,
                 "max_reaction_count": 1, "accepted_gift_types": dict.fromkeys(
                     ("unlimited_gifts", "limited_gifts", "unique_gifts", "premium_subscription",
                      "gifts_from_channels"), False)}
        result = {"id": 3, "is_bot": True, "first_name": "b", "username": "b"} if name == "getMe" else group
        if name == "sendPoll":
            self.sent.append((request_data, kwargs))
            data = request_data.json_parameters
            options = [{"persistent_id": str(i), "text": o["text"], "voter_count": 0}
                       for i, o in enumerate(json.loads(data["options"]))]
            photo = [{"file_id": "x", "file_unique_id": "x", "width": 1, "height": 1}]
            result = {"message_id": 42, "date": 0, "chat": {"id": -20, "type": "supergroup", "title": "G"},
                      "poll": {"id": "p", "question": data["question"], "options": options,
                               "total_voter_count": 0, "is_closed": False, "is_anonymous": False, "type": "regular",
                               "allows_multiple_answers": False, "allows_revoting": True, "members_only": False,
                               "media": {"photo": photo}}}
        return 200, json.dumps({"ok": True, "result": result}).encode()


@pytest.mark.parametrize("pictures", [None, [b"away-jpeg", b"home-jpeg"]])
def test_library_really_uploads_both_answer_pictures(tmp_path, pictures):
    store = Store(tmp_path / "db")
    store.set_group(3, 7, -20, enabled=True)
    wire = Wire()

    async def send():
        async with Bot("3:test", request=wire, get_updates_request=Wire()) as bot:
            return await bot_module.post_native_poll(
                store, bot, 7, -20, "nba:123", "digest", bot_module.InputMediaPhoto("dm-photo"),
                "Half: A 2, B 3. Who covers the full game?", "", ["A +2.5 -110", "B -2.5 -110"], pictures=pictures)

    assert asyncio.run(send()) == 42
    (data, kwargs), = wire.sent
    options = json.loads(data.json_parameters["options"])
    assert "description" not in data.json_parameters and kwargs["read_timeout"] == 30
    assert [o["text"] for o in options] == ["A +2.5 -110", "B -2.5 -110"]
    if pictures is None:
        assert not any("media" in o for o in options) and not data.multipart_data
        return
    assert [o["media"]["media"] for o in options] == ["attach://answer0", "attach://answer1"]
    files = data.multipart_data
    assert {k: v[1] for k, v in files.items()} == {"answer0": b"away-jpeg", "answer1": b"home-jpeg"}

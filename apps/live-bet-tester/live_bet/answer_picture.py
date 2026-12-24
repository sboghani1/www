"""Square team-logo picture shown beside each native poll answer."""
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from urllib.request import Request, urlopen

from PIL import Image, ImageChops

log = logging.getLogger(__name__)
SIZE, DARK = 512, "#161824"


def logo_url(team):
    """ESPN's 500px logo drawn for dark backgrounds, or "" when it lists none."""
    for logo in team.get("logos") or []:
        if set(logo.get("rel") or []) == {"full", "dark"}:
            href = logo.get("href") or ""
            return href if href.startswith("https://a.espncdn.com/") else ""
    return ""


def blends(logo, color):
    """True when most of the logo is nearly the tile's own color (Houston's red on red)."""
    solid = logo.getchannel("A").point(lambda a: 255 if a > 127 else 0)
    apart = ImageChops.difference(logo.convert("RGB"), Image.new("RGB", logo.size, color)).split()
    near = ImageChops.lighter(ImageChops.lighter(apart[0], apart[1]), apart[2]).point(
        lambda v: 255 if v < 48 else 0)
    total = solid.histogram()[255]
    return not total or ImageChops.multiply(solid, near).histogram()[255] / total > 0.75


def tile(data, color):
    logo = Image.open(BytesIO(data)).convert("RGBA")
    logo = logo.crop(logo.getchannel("A").getbbox())
    logo.thumbnail((400, 400))
    image = Image.new("RGB", (SIZE, SIZE), DARK if blends(logo, color) else color)
    image.paste(logo, ((SIZE - logo.width) // 2, (SIZE - logo.height) // 2), logo)
    out = BytesIO()
    image.save(out, "JPEG", quality=92)
    return out.getvalue()


def fetch(url):
    with urlopen(Request(url, headers={"User-Agent": "LiveBetTester/0.1"}), timeout=10) as response:
        return response.read()


def answer_pictures(cache_dir, game):
    """Away and home tiles for a frozen halftime card. None (a plain poll) if either is missing."""
    try:
        sport, event = game.split(":")
        teams = json.loads((cache_dir / f"{sport}-{event}-half.json").read_text())["teams"]
        if len(teams) != 2 or not all(t.get("logo") for t in teams):
            return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(lambda t: tile(fetch(t["logo"]), t["color"]), teams))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("No answer pictures for %s: %s", game, exc)
        return None

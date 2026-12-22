"""Telegram-sized card; the renderer never receives a final or a box score."""
from io import BytesIO
from textwrap import wrap

from PIL import Image, ImageDraw, ImageFont

from .markets import PERIODS


def font(size, bold=False):
    for name in (("DejaVuSans-Bold.ttf", "Arial Bold.ttf") if bold else ("DejaVuSans.ttf", "Arial.ttf")):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def png(h):
    rows = (("Quarter 1", *h.q1), ("Quarter 2", *h.q2), *h.stats)
    top = 260
    footer = top + 64 * len(rows) + 22
    story = wrap(h.story, 39)
    image = Image.new("RGB", (800, footer + len(story) * 44 + 48), "#102337")
    d = ImageDraw.Draw(image)

    def text(x, y, value, size, color="white", *, bold=False, anchor="lm"):
        d.text((x, y), str(value), fill=color, font=font(size, bold), anchor=anchor)

    text(32, 38, f"{h.sport.upper()}   /   HALFTIME", 31, "#83dfd1", bold=True)
    text(32, 89, "AWAY", 23, "#bdccd6")
    text(432, 89, "HOME", 23, "#bdccd6")
    for i, x in enumerate((32, 432)):
        text(x, 137, h.abbr[i], 51, bold=True)
        text(x + 162, 137, h.scores[i], 58, "#83dfd1", bold=True)
    d.line((32, 184, 768, 184), fill="#526578", width=2)
    text(32, 221, "FIRST HALF", 28, "#bdccd6", bold=True)
    for i, x in enumerate((550, 718)):
        text(x, 221, h.abbr[i], 28, "#bdccd6", anchor="mm")
    for n, (label, a, b) in enumerate(rows):
        y = top + n * 64
        if n % 2 == 0:
            d.rounded_rectangle((20, y, 780, y + 60), radius=9, fill="#1b364c")
        text(32, y + 30, label, 33)
        text(550, y + 30, a, 34, bold=True, anchor="mm")
        text(718, y + 30, b, 34, bold=True, anchor="mm")
    for n, line in enumerate(story):
        text(32, footer + 18 + 44 * n, line, 34, "#83dfd1")
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def prompt(board, mode):
    h, c = board.half, board.capture
    header = f"{mode.upper()} · {h.sport.upper()} · {' @ '.join(h.names)}\n{h.start[:10]} · Halftime"
    if not c:
        return header + "\nStats only: no verified halftime prices. No pick recorded.", []
    rows = []
    rules = set()
    available = set()
    for i in range(0, len(c.choices), 2):
        pair = c.choices[i:i + 2]
        short = "Game" if pair[0].period == "game" else "2H"
        rows.append([(f"{short} · {q.label(h)}", i + j) for j, q in enumerate(pair)])
        rules.add(f"{PERIODS[pair[0].period]} {pair[0].market}: "
                  f"{'includes OT' if pair[0].include_ot else 'regulation only'}")
        available.add((pair[0].period, pair[0].market))
    rows.append([("Pass", -1)])
    missing = [f"{label} {m}" for p, label in PERIODS.items() for m in ("spread", "total")
               if (p, m) not in available]
    source = "manual observation" if c.evidence.startswith("Manual:") else "captured"
    return (f"{header}\n{c.book} · {source} {c.at}\n" + "\n".join(sorted(rules)) +
            ("\nNot quoted: " + ", ".join(missing) if missing else "") +
            "\nWhich side would you take? One practice choice; no wager.", rows)

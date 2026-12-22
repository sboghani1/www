"""Telegram-sized card; the renderer never receives a final or a box score."""
from io import BytesIO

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
    ink, muted = "#161824", "#585f6e"
    border, neutral, leading = "#d9dde5", "#e9edf3", "#83cdaa"
    stats_top = 516
    footer = stats_top + (66 * len(h.stats) if h.stats else 54) + 22
    story = [h.story] if font(30).getlength(h.story) <= 736 else h.story.replace(". ", ".\n").splitlines()
    image = Image.new("RGB", (800, footer + len(story) * 40 + 28), "#f5f7fb")
    d = ImageDraw.Draw(image)

    def text(x, y, value, size, color=ink, *, bold=False, anchor="lm"):
        d.text((x, y), str(value), fill=color, font=font(size, bold), anchor=anchor)

    text(32, 53, "Scoring Summary", 44, bold=True)
    text(768, 53, f"{h.sport.upper()}  /  HALFTIME", 23, muted, bold=True, anchor="rm")
    d.rounded_rectangle((32, 104, 768, 366), radius=26, outline=border, width=2)
    columns = (350, 497, 660)
    for x, label in zip(columns, ("Q1", "Q2", "Half")):
        text(x, 135, label, 28, ink if label == "Half" else muted, bold=label == "Half", anchor="mm")
    d.line((33, 166, 767, 166), fill=border, width=2)
    scores = list(zip(h.abbr, h.q1, h.q2, h.scores))
    scores.append(("TOTAL", sum(h.q1), sum(h.q2), sum(h.scores)))
    for n, (name, q1, q2, total) in enumerate(scores):
        y = 201 + n * 65
        text(62, y, name, 32, muted if n == 2 else ink, bold=True)
        for x, value in zip(columns, (q1, q2, total)):
            text(x, y, value, 35, bold=x == columns[-1], anchor="mm")

    text(32, 422, "Team Stats", 44, bold=True)
    if h.stats:
        text(32, 479, h.abbr[0], 33, bold=True)
        text(768, 479, h.abbr[1], 33, bold=True, anchor="rm")
        for n, (label, away, home) in enumerate(h.stats):
            y = stats_top + n * 66
            if label in ("Field goals", "Free throws"):
                (am, aa), (hm, ha) = (map(int, s.split("/")) for s in (away, home))
                diff = am * ha - hm * aa if aa and ha else 0
            else:
                diff = home - away if label in ("Sacks taken", "Turnovers lost") else away - home
            for left, value, ahead in ((32, away, diff > 0), (584, home, diff < 0)):
                d.rounded_rectangle((left, y, left + 184, y + 56), radius=10,
                                    fill=leading if ahead else neutral)
                text(left + 92, y + 28, value, 34, bold=True, anchor="mm")
            if label in ("Field goals", "Free throws"):
                text(400, y + 17, label, 29, muted, anchor="mm")
                text(400, y + 43, "made / attempted", 20, muted, anchor="mm")
            else:
                text(400, y + 28, label, 30, muted, anchor="mm")
    else:
        text(32, 492, "First-half team stats unavailable.", 30, muted)

    d.line((32, footer - 13, 768, footer - 13), fill=border, width=2)
    for n, line in enumerate(story):
        text(32, footer + 20 + 40 * n, line, 30)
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

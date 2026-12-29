"""Wide first-half card: options above each team's player or drive tables."""

from functools import lru_cache
from io import BytesIO
from PIL import Image, ImageDraw

from .card import font
from .first_half import PLAYER_COLS, UNAVAILABLE

cached_font = lru_cache(maxsize=32)(font)


def tint(color, weight, base=255):
    return tuple(round(base * (1 - weight) + int(color[i : i + 2], 16) * weight) for i in (1, 3, 5))


def comparison(value):
    if value == UNAVAILABLE:
        return None
    value = str(value)
    if "/" in value:
        a, b = map(int, value.split("/"))
        return a / b if b else None
    if ":" in value:
        m, s = map(int, value.split(":"))
        return m * 60 + s
    return float(value)


def wide_png(report, baseline=None, closing=None):
    teams = report.teams
    nba = report.sport == "nba"
    side_w, mid_x, mid_w, gap = 636, 684, 612, 24
    lefts = (24, mid_x + mid_w + gap)
    top = 480
    panel_heights = [
        (
            235 + 42 * max(len(t.starters), 1) + 160 + 42 * max(len(t.bench), 1)
            if nba
            else 150 + 43 * max(len(t.possessions), 1)
        )
        for t in teams
    ]
    stat_h = 122 + 46 * len(report.stats)
    body_end = top + max(max(panel_heights), stat_h + (375 if nba else 0))
    width, height = lefts[1] + side_w + 24, body_end + 112
    image = Image.new("RGB", (width, height), "#f5f7fb")
    d = ImageDraw.Draw(image)
    ink, muted, border = "#162432", "#536575", "#c5d0da"

    def text(x, y, value, sz=24, col=ink, bold=False, anchor="lm", limit=None):
        s = str(value)
        if limit is not None:
            while sz > 14 and cached_font(sz, bold).getlength(s) > limit:
                sz -= 1
            if cached_font(sz, bold).getlength(s) > limit:
                while s and cached_font(sz, bold).getlength(s + "…") > limit:
                    s = s[:-1]
                s += "…"
        d.text((x, y), s, fill=col, font=cached_font(sz, bold), anchor=anchor)

    def box(x, y, w, h, fill, outline=None, r=12):
        d.rounded_rectangle((x, y, x + w, y + h), radius=r, fill=fill, outline=outline, width=2)

    def rule(x, y, w):
        d.line((x, y, x + w, y), fill=border, width=2)

    for i, (x, t) in enumerate(zip(lefts, teams)):
        color = tint(t.color, 0.74, 14)
        box(x, 24, side_w, 60, tint(t.color, 0.12), color)
        nickname = t.name if len(t.name) < 25 else t.abbr
        handicap = t.spread.split()[0] if t.spread != UNAVAILABLE else ""
        text(
            x + side_w / 2,
            54,
            f"Option {i + 1} · {nickname} {handicap}".strip(),
            34,
            color,
            True,
            "mm",
            side_w - 25,
        )
        box(x, 100, side_w, 218, color)
        text(x + 20, 135, t.name.upper(), 27, "white", True, limit=side_w - 40)
        text(x + 20, 185, "HALFTIME  /  FULL-GAME SPREAD", 19, "#deebf2", True)
        text(
            x + 16,
            248,
            t.spread if t.spread != UNAVAILABLE else "No verified quote",
            44,
            "white",
            True,
            limit=side_w - (220 if closing else 32),
        )
        if closing:
            text(x + side_w - 20, 185, "CLOSING LINE", 19, "#deebf2", True, "rm")
            text(x + side_w - 20, 248, f"{closing[i]:+g}" if closing[i] else "PK", 44, "white", True, "rm")
        detail = (
            "At the break only · not yet available"
            if report.phase != "Halftime"
            else "No first-half sportsbook capture available"
        )
        if handicap:
            equivalent = float(handicap) + t.points - teams[1 - i].points
            detail = f"2H equivalent {equivalent:+g} · calculated, not a quoted line"
        text(x + 20, 291, detail, 19, "#deebf2", limit=side_w - 40)

        def table(y, title, headers, rows, player=False):
            hh = 104 + 42 * max(len(rows), 1) + (43 if player and rows else 0)
            box(x, y, side_w, hh, "white", border)
            box(x, y, side_w, 49, color, r=10)
            text(x + 14, y + 26, title, 29, "white", True, limit=side_w - 30)
            if player:
                centers = [x + 218 + j * 54 for j in range(8)]
            else:
                centers = [x + 64, x + 157, x + 250, x + 352]
            text(x + 13, y + 77, headers[0], 19, muted, True)
            for j, h in enumerate(headers[1:]):
                text(centers[j], y + 77, h, 18, muted, True, "lm" if not player and j == 3 else "mm")
            for n, row in enumerate(rows):
                yy = y + 99 + n * 42
                if not n % 2:
                    d.rectangle((x + 3, yy, x + side_w - 3, yy + 40), fill=tint(t.color, 0.055))
                text(x + 13, yy + 21, row[0], 23, ink, True, limit=180 if player else 32)
                for j, val in enumerate(row[1:]):
                    result = not player and j == 3
                    text(
                        centers[j],
                        yy + 21,
                        val,
                        23,
                        ink,
                        result,
                        "lm" if result else "mm",
                        265 if result else 51,
                    )
            if not rows:
                text(x + 14, y + 119, "No verified rows for this period.", 22, muted)
            elif player:
                total_y = y + hh - 42
                rule(x + 10, total_y, side_w - 20)
                totals = []
                for j, label in ((2, "PTS"), (3, "REB"), (4, "AST")):
                    values = [str(row[j]) for row in rows]
                    if all(v.isdecimal() for v in values):
                        totals.append(f"{sum(map(int, values))} {label}")
                text(x + 14, total_y + 22, "Combined", 20, muted, True)
                text(x + side_w - 14, total_y + 22, "   ·   ".join(totals), 22, color, True, "rm")
            return hh

        if nba:
            y = (
                top
                + table(
                    top,
                    f"{t.abbr} starters",
                    ("Player", *PLAYER_COLS),
                    [(name, *vals) for name, vals in t.starters],
                    True,
                )
                + 32
            )
            table(
                y,
                f"{t.abbr} bench · played",
                ("Player", *PLAYER_COLS),
                [(name, *vals) for name, vals in t.bench],
                True,
            )
        else:
            table(
                top,
                f"{t.abbr} first-half drives",
                ("#", "Time", "Plays", "Yards", "Result"),
                t.possessions,
            )

    mid = mid_x + mid_w // 2
    text(mid_x, 47, "First-half report", 36, ink, True)
    text(mid_x + mid_w, 48, report.sport.upper(), 23, muted, True, "rm")
    text(
        mid_x,
        101,
        " at ".join(t.abbr for t in teams) + "   /   " + report.phase,
        26,
        ink,
        True,
        limit=mid_w,
    )
    text(mid_x, 150, "Full-game total: " + report.total, 24, ink, True, limit=mid_w)
    text(
        mid_x,
        186,
        (report.market_source + " · " + report.market_stamp)
        if report.market_stamp
        else "No verified halftime market captured",
        20,
        muted,
    )
    rule(mid_x, 220, mid_w)
    text(mid_x, 260, "Scoring Summary", 33, ink, True)
    xs = [mid_x + 275, mid_x + 395, mid_x + 523]
    for cx, label in zip(xs, ("Q1", "Q2", "1H")):
        text(cx, 304, label, 20, muted, True, "mm")
    for i, t in enumerate(teams):
        y = 322 + 42 * i
        box(mid_x, y, mid_w, 40, tint(t.color, 0.72, 20), r=5)
        text(mid_x + 15, y + 20, t.abbr, 25, "white", True)
        for cx, val in zip(xs, (t.q1, t.q2 if t.q2 is not None else UNAVAILABLE, t.points)):
            text(cx, y + 20, val, 27, "white", True, "mm")
    text(mid_x + 12, 431, "TOTAL", 21, muted, True)
    for cx, val in zip(
        xs,
        (
            sum(t.q1 for t in teams),
            sum(t.q2 for t in teams) if teams[0].q2 is not None else UNAVAILABLE,
            sum(t.points for t in teams),
        ),
    ):
        text(cx, 431, val, 25, ink, True, "mm")
    rule(mid_x, 460, mid_w)
    text(mid_x, top + 19, "First-half Team Stats", 32, ink, True)
    for i, t in enumerate(teams):
        x = mid_x if not i else mid_x + mid_w - 150
        box(x, top + 52, 150, 41, tint(t.color, 0.72, 20), r=6)
        text(x + 75, top + 73, t.abbr, 24, "white", True, "mm")
    for n, (label, a, b) in enumerate(report.stats):
        y = top + 103 + n * 46
        text(mid, y + 18, label, 23, muted, False, "mm", mid_w - 310)
        values = [comparison(a), comparison(b)]
        for i, (t, val) in enumerate(zip(teams, (a, b))):
            x = mid_x if not i else mid_x + mid_w - 150
            lead = None not in values and (
                (values[i] < values[1 - i])
                if label in ("Sacks taken", "Team turnovers", "Turnovers lost")
                else values[i] > values[1 - i]
            )
            box(x, y, 150, 37, tint(t.color, 0.30 if lead else 0.09), r=6)
            text(x + 75, y + 18, val, 24, ink, True, "mm")
    if nba:
        y = top + stat_h + 20
        rule(mid_x, y, mid_w)
        text(mid_x, y + 32, "Season averages · before tip", 27, ink, True)
        if baseline:
            # Each team has two average columns and one rank, solely for full games.
            cx = [mid_x + i for i in (124, 221, 306, 400, 497, 582)]
            for i, t in enumerate(teams):
                box(cx[3 * i] - 44, y + 55, 266, 35, tint(t.color, 0.14), r=6)
                text(cx[3 * i + 1], y + 73, t.abbr, 22, ink, True, "mm")
                text(cx[3 * i], y + 120, "1st half", 18, muted, True, "mm")
                text(cx[3 * i + 1], y + 120, "Full game", 18, muted, True, "mm")
                text(cx[3 * i + 2], y + 109, "Full game", 17, muted, True, "mm")
                text(cx[3 * i + 2], y + 131, "rank", 17, muted, True, "mm")
            text(mid_x, y + 120, "Stat", 19, muted, True)
            rule(mid_x, y + 149, mid_w)
            for n, k in enumerate(("FG", "3PT", "2PT", "FT", "TO")):
                yy = y + 169 + n * 32
                if not n % 2:
                    box(mid_x, yy - 15, mid_w, 30, "#edf1f5", r=4)
                text(mid_x + 3, yy, "Turnovers" if k == "TO" else k, 18, ink, True, limit=76)
                for i, (_, metrics) in enumerate(baseline):
                    for j in (0, 1, 2):
                        text(
                            cx[3 * i + j], yy, metrics[k, j], 18, ink, j != 0, "mm", 88 if j < 2 else 58
                        )
            text(
                mid_x,
                y + 325,
                "Full game rank: all 30 NBA teams; ties share a rank.",
                17,
                muted,
                limit=mid_w,
            )
            text(
                mid_x,
                y + 350,
                "Higher shooting percentage or fewer turnovers per game ranks first.",
                17,
                muted,
                limit=mid_w,
            )
        else:
            text(mid_x, y + 72, "Verified season figures unavailable.", 22, muted)
    rule(24, body_end + 15, width - 48)
    text(
        26,
        body_end + 45,
        " · ".join(report.notes) or "Only Q1/Q2 data shown.",
        23,
        muted,
        limit=width - 52,
    )
    text(
        26,
        body_end + 79,
        f"Source: ESPN {report.sport.upper()} event {report.event} · 2H prices not inferred",
        18,
        muted,
    )
    buf = BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()

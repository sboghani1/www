"""Telegram text and buttons for the hidden-line bait board and the record."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, tzinfo
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .models import Game, format_price, nickname, parse_timestamp, profit


BOARD_DAYS = 3
TELEGRAM_TEXT_LIMIT = 4096


def board_window(now: datetime, eastern: tzinfo) -> tuple[datetime, datetime]:
    """Today and the next two days, Eastern time."""
    today = now.astimezone(eastern).replace(hour=0, minute=0, second=0, microsecond=0)
    return today, today + timedelta(days=BOARD_DAYS)


def is_open(game: Game, present: set[str], now: datetime) -> bool:
    """Not started and currently posted with a moneyline on Bovada."""
    return game.start > now and game.id in present and game.has_line


def matchup(game: Game) -> str:
    return f"{nickname(game.away)} @ {nickname(game.home)}"


def side_label(game: Game, side: str, price: int | None = None) -> str:
    return f"{nickname(game.team(side))} {format_price(price if price is not None else game.price(side))}"


def describe_pick(pick: dict[str, Any]) -> str:
    return f"{nickname(pick['team'])} {format_price(pick['price'])}"


def _result_mark(pick: dict[str, Any]) -> str:
    if pick["result"] is None:
        return ""
    score = (
        f" {pick['away_score']}-{pick['home_score']}"
        if pick["away_score"] is not None
        else ""
    )
    return {"win": " ✅", "loss": " ❌", "void": " ⚪ void"}[pick["result"]] + score


def format_board(
    games: list[Game],
    present: set[str],
    revealed: set[str],
    picks: dict[str, dict[str, Any]],
    now: datetime,
    eastern: tzinfo,
) -> str:
    lines = [
        "🏒 NHL moneylines (Bovada). Think about each game, tap 👀 to see its "
        "line, then tap the side that looks too easy to pass up:"
    ]
    today = now.astimezone(eastern).date()
    day = None
    for game in games:
        local = game.start.astimezone(eastern)
        if local.date() != day:
            day = local.date()
            offset = (day - today).days
            title = "Today" if offset == 0 else "Tomorrow" if offset == 1 else f"{day:%A}"
            lines.append("")
            lines.append(f"{title}, {day:%a %b %-d}")
        pick = picks.get(game.id)
        if game.start <= now:
            status = "started"
        elif not is_open(game, present, now):
            status = "off the board"
        elif game.id not in revealed and pick is None:
            status = "🙈 line hidden"
        else:
            status = f"{side_label(game, 'a')} / {side_label(game, 'h')}"
        line = f"• {local:%-I:%M %p} {game.away} @ {game.home}: {status}"
        if pick is not None:
            line += f" · 🎣 {describe_pick(pick)}{_result_mark(pick)}"
        lines.append(line)
    text = "\n".join(lines)
    if len(text) > TELEGRAM_TEXT_LIMIT:
        text = text[: TELEGRAM_TEXT_LIMIT - 2].rsplit("\n", 1)[0] + "\n…"
    return text


def side_buttons(game: Game, action: str = "pick") -> list[InlineKeyboardButton]:
    """Away and home buttons carrying the price shown, so a tap records the
    number you saw."""
    return [
        InlineKeyboardButton(
            side_label(game, side),
            callback_data=f"{action}:{side}:{game.price(side)}:{game.id}"[:64],
        )
        for side in ("a", "h")
    ]


def board_keyboard(
    games: list[Game],
    present: set[str],
    revealed: set[str],
    picks: dict[str, dict[str, Any]],
    now: datetime,
) -> InlineKeyboardMarkup:
    """👀 for each hidden open game, its two sides once revealed, nothing
    once picked, started or off the board."""
    rows = []
    hidden = 0
    for game in games:
        if game.id in picks or not is_open(game, present, now):
            continue
        if game.id in revealed:
            rows.append(side_buttons(game))
        else:
            hidden += 1
            rows.append(
                [
                    InlineKeyboardButton(
                        f"👀 {matchup(game)}", callback_data=f"show:{game.id}"[:64]
                    )
                ]
            )
    if hidden > 1:
        rows.append([InlineKeyboardButton("👀 Reveal all", callback_data="show:*")])
    return InlineKeyboardMarkup(rows)


def format_confirmation(
    pick: dict[str, Any], book_price: int | None, eastern: tzinfo
) -> str:
    start = parse_timestamp(pick["start"]).astimezone(eastern)
    lines = [
        f"🎣 Bait logged: {nickname(pick['team'])} ML {format_price(pick['price'])} @ Bovada",
        f"{pick['away']} @ {pick['home']}, {start:%a %b %-d %-I:%M %p} ET",
    ]
    if book_price is None:
        lines.append("Bovada has no moneyline on this game right now.")
    elif book_price != pick["price"]:
        lines.append(f"Bovada has moved to {format_price(book_price)} since the board was drawn.")
    return "\n".join(lines)


def undo_keyboard(pick: dict[str, Any]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("↩️ Undo & re-pick", callback_data=f"undo:{pick['id']}")]]
    )


# --- /stats -----------------------------------------------------------------


def price_bucket(price: int) -> str:
    if price <= -200:
        return "Big favorite (-200 or more)"
    if price <= -151:
        return "Favorite (-151 to -199)"
    if price < 100:
        return "Small favorite (-101 to -150)"
    if price <= 150:
        return "Small dog (+100 to +150)"
    return "Dog (+151 or more)"


def _line(name: str, picks: list[dict[str, Any]]) -> str:
    wins = sum(p["result"] == "win" for p in picks)
    losses = sum(p["result"] == "loss" for p in picks)
    units = sum(profit(p["price"], p["result"] == "win") for p in picks)
    return f"• {name}: {wins}-{losses}, {units:+.2f}u"


def format_stats(picks: list[dict[str, Any]], eastern: tzinfo) -> str:
    graded = [p for p in picks if p["result"] in ("win", "loss")]
    pending = [p for p in picks if p["result"] is None]
    voids = sum(p["result"] == "void" for p in picks)
    if not picks:
        return "No NHL bait yet. Send /bait to see today's games."
    lines = ["🏒 NHL bait record (1 unit per pick at the price you took)"]
    if graded:
        lines.append(_line("All", graded))
        groups: dict[str, dict[str, list[dict[str, Any]]]] = {
            "By price": defaultdict(list),
            "Home or road": defaultdict(list),
        }
        order = [
            "Big favorite (-200 or more)",
            "Favorite (-151 to -199)",
            "Small favorite (-101 to -150)",
            "Small dog (+100 to +150)",
            "Dog (+151 or more)",
        ]
        for pick in graded:
            groups["By price"][price_bucket(pick["price"])].append(pick)
            groups["Home or road"]["Home team" if pick["side"] == "h" else "Road team"].append(pick)
        for title, buckets in groups.items():
            lines.append("")
            lines.append(title)
            keys = [k for k in order if k in buckets] if title == "By price" else sorted(buckets)
            for key in keys:
                lines.append(_line(key, buckets[key]))
        lines.append("")
        lines.append("Last 10")
        for pick in graded[-10:]:
            day = parse_timestamp(pick["start"]).astimezone(eastern)
            lines.append(
                f"• {day:%b %-d} {describe_pick(pick)} "
                f"({nickname(pick['away'])} @ {nickname(pick['home'])}){_result_mark(pick)}"
            )
    else:
        lines.append("Nothing graded yet.")
    if pending:
        lines.append("")
        lines.append(f"Pending: {len(pending)} ({', '.join(describe_pick(p) for p in pending)})")
    if voids:
        lines.append(f"Void (postponed/canceled): {voids}")
    return "\n".join(lines)

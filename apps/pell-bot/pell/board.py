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


def can_see_others(
    game: Game, revealed: set[str], picks: dict[str, dict[str, Any]], now: datetime
) -> bool:
    """Other members' picks carry the price, so they show only on a game
    whose line you've seen: revealed, picked, or started."""
    return game.id in revealed or game.id in picks or game.start <= now


def describe_others(
    game: Game,
    others: list[dict[str, Any]],
    revealed: set[str],
    picks: dict[str, dict[str, Any]],
    now: datetime,
) -> str:
    """'👥 Sam Flyers +100, Alex Panthers -125', or a bare count while the
    line is still hidden from you."""
    if not others:
        return ""
    if not can_see_others(game, revealed, picks, now):
        return f"👥 {len(others)} pick{'s' if len(others) != 1 else ''}"
    return "👥 " + ", ".join(
        f"{other['name']} {describe_pick(other)}{_result_mark(other)}" for other in others
    )


def _day_title(day, today) -> str:
    offset = (day - today).days
    if offset == 0:
        return "Today"
    if offset == 1:
        return "Tomorrow"
    if offset == -1:
        return "Yesterday"
    return f"{day:%A}"


def _fit(text: str) -> str:
    if len(text) > TELEGRAM_TEXT_LIMIT:
        text = text[: TELEGRAM_TEXT_LIMIT - 2].rsplit("\n", 1)[0] + "\n…"
    return text


def format_board(
    games: list[Game],
    present: set[str],
    revealed: set[str],
    picks: dict[str, dict[str, Any]],
    now: datetime,
    eastern: tzinfo,
    others: dict[str, list[dict[str, Any]]] | None = None,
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
            lines.append("")
            lines.append(f"{_day_title(day, today)}, {day:%a %b %-d}")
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
        crowd = describe_others(game, (others or {}).get(game.id, []), revealed, picks, now)
        if crowd:
            line += f" · {crowd}"
        lines.append(line)
    return _fit("\n".join(lines))


def format_everyone(
    games: list[Game],
    revealed: set[str],
    mine: dict[str, dict[str, Any]],
    others: dict[str, list[dict[str, Any]]],
    now: datetime,
    eastern: tzinfo,
) -> str:
    """/picks: every member's picks, game by game (yesterday through the
    board's last day). Hidden games show only how many picks they have."""
    lines = ["👥 Everyone's Pell picks"]
    today = now.astimezone(eastern).date()
    day = None
    for game in games:
        if game.id not in mine and not others.get(game.id):
            continue
        local = game.start.astimezone(eastern)
        if local.date() != day:
            day = local.date()
            lines.append("")
            lines.append(f"{_day_title(day, today)}, {day:%a %b %-d}")
        lines.append(f"• {local:%-I:%M %p} {matchup(game)}")
        if game.id in mine:
            pick = mine[game.id]
            lines.append(f"   You: {describe_pick(pick)}{_result_mark(pick)}")
        crowd = others.get(game.id, [])
        if crowd and not can_see_others(game, revealed, mine, now):
            lines.append(f"   👥 {len(crowd)} pick{'s' if len(crowd) != 1 else ''} · 👀 the line on /bait to see them")
        else:
            for other in crowd:
                lines.append(f"   {other['name']}: {describe_pick(other)}{_result_mark(other)}")
    if len(lines) == 1:
        return "No Pell picks from yesterday through the next two days yet."
    return _fit("\n".join(lines))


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
    prefix: str = "",
) -> InlineKeyboardMarkup:
    """👀 for each hidden open game, its two sides once revealed, nothing
    once picked, started or off the board. ``prefix`` 'a' marks the buttons
    of a 🆕 alert, so a tap redraws the alert instead of a board."""
    rows = []
    hidden = 0
    for game in games:
        if game.id in picks or not is_open(game, present, now):
            continue
        if game.id in revealed:
            rows.append(side_buttons(game, f"{prefix}pick"))
        else:
            hidden += 1
            rows.append(
                [
                    InlineKeyboardButton(
                        f"👀 {matchup(game)}", callback_data=f"{prefix}show:{game.id}"[:64]
                    )
                ]
            )
    if hidden > 1:
        rows.append([InlineKeyboardButton("👀 Reveal all", callback_data=f"{prefix}show:*")])
    return InlineKeyboardMarkup(rows)


def format_new_games(
    games: list[Game],
    present: set[str],
    revealed: set[str],
    picks: dict[str, dict[str, Any]],
    now: datetime,
    eastern: tzinfo,
    others: dict[str, list[dict[str, Any]]] | None = None,
) -> str:
    """The 🆕 alert: the board's lines for just these games."""
    lines = format_board(games, present, revealed, picks, now, eastern, others).split("\n")
    lines[0] = (
        f"🆕 New NHL bait to consider ({len(games)} game{'s' if len(games) != 1 else ''}). "
        "Think about each game, then tap 👀 to see its line:"
    )
    return "\n".join(lines)


def format_confirmation(
    pick: dict[str, Any],
    book_price: int | None,
    eastern: tzinfo,
    others: list[dict[str, Any]] | None = None,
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
    if others:
        lines.append(
            "👥 Also on this game: "
            + ", ".join(f"{other['name']} {describe_pick(other)}" for other in others)
        )
    return "\n".join(lines)


# --- members ----------------------------------------------------------------


def display_name(first_name: str | None, username: str | None, user_id: int) -> str:
    return (first_name or "").strip() or (f"@{username}" if username else f"User {user_id}")


def format_members(members: list[dict[str, Any]], owner_id: int, eastern: tzinfo) -> str:
    lines = [f"👥 Pell members ({len(members)})"]
    for member in members:
        joined = parse_timestamp(member["joined_at"]).astimezone(eastern)
        handle = f" @{member['username']}" if member["username"] else ""
        role = " · owner" if member["user_id"] == owner_id else f" · joined {joined:%b %-d}"
        lines.append(f"• {member['name']}{handle}{role} · {member['picks']} picks")
    return "\n".join(lines)


def members_keyboard(members: list[dict[str, Any]], owner_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"🚫 Remove {member['name']}", callback_data=f"remove:{member['user_id']}"
                )
            ]
            for member in members
            if member["user_id"] != owner_id
        ]
    )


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
    lines = ["🏒 Your NHL bait record (1 unit per pick at the price you took)"]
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

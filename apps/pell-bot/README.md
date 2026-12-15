# Pell — NHL bait tracker bot

Private Telegram bot (display name **Pell**) for logging NHL moneyline sides
that look too easy to pass up, so the kinds of "easy" picks that lose show up
over time. It is Bell's bait tracker (`apps/decision-helper-bot`) cut down to
the hidden-line flow, for the NHL and moneylines only. No voice notes, no
Claude calls. Unprompted, it only sends 🆕 new-game alerts and tells an
inviter that someone joined.

## Members

- Invite-only. The owner is `TELEGRAM_ALLOWED_USER_ID`. `/invite` (owner only)
  returns a `https://t.me/<bot>?start=<code>` link that works once and expires
  after 7 days. Opening it makes that Telegram user a member. Anyone else gets
  "invite-only" and is ignored.
- `/members` (owner only) lists members with their pick counts and a
  🚫 Remove button. Removed members keep their picks in the history.
- Reveals, picks and `/stats` are per member. Everyone's picks are visible on
  the board and in `/picks` (yesterday through the board's last day). Another
  member's pick shows its price only on a game whose line you've seen
  (revealed, picked, or started). Otherwise you see just a count
  (`👥 2 picks`), so nobody's pick gives a hidden line away.

## Flow

- `/bait` (or `/games`) lists today's and the next two days' NHL games
  (Eastern time) with every line hidden (`🙈 line hidden`) and a 👀 button
  per game, plus **👀 Reveal all** when more than one is hidden.
- 👀 reveals that game's Bovada moneyline in place and turns its button into
  the two sides (`Panthers -120` / `Flyers +100`). A reveal is stored, so the
  game stays revealed on later boards.
- Tapping a side logs it at the price on the button (`picks.price`), along
  with Bovada's price at the tap (`book_price`) and the reveal time. The
  board redraws with `🎣 Panthers -120`, and a confirmation offers
  **↩️ Undo & re-pick** until puck drop. One pick per game.
- Started games, and games with no Bovada moneyline (not posted or pulled,
  shown as "off the board"), have no buttons.
- **🆕 New games.** Bovada is read every 5 minutes (`pell-alerts` job). A
  game in the board's window that gets a moneyline for the first time is
  batched. A batch goes out once no new game has appeared for 15 minutes, or
  an hour after its first game, as one message per member: lines hidden, a
  👀 button per game (`ashow:`), and the sides once revealed (`apick:`).
  Tapping redraws only that alert's games. Each member gets each game once.
  Skipped: games first seen before they joined, games they already revealed
  or picked, and games that started or were pulled. Quiet hours are
  11 PM–9 AM: Pacific for the owner, Eastern for everyone else. Alerts wait
  and go out at 9 AM. The first run only seeds the games already posted
  (`new_games.seeded`). A member who blocked the bot is recorded once and not
  retried.
- `/stats`: your own record and units (1 unit per pick at the price taken) overall, by
  price range and home or road, the last 10 graded picks, and pending picks.

## Data

- Lines: Bovada's public `/hockey` feed (`pell/bovada.py`), filtered to
  the `/hockey/nhl` block. The league path can serve a stale empty CDN copy.
  There is no key and no credits. It's read on `/bait` and at most every 30
  seconds on taps.
- Results: ESPN's NHL scoreboard (`pell/espn.py`), mirror host first, every
  10 minutes for picks whose game started 2.5+ hours ago. Overtime and
  shootouts count. Postponed or canceled games are `void`.
- State: `/var/lib/pell-bot/pell.db` (SQLite: `games`, `users`, `invites`,
  `new_games`, and per-member `reveals`, `picks` and `alerts`), owned by `receptionist-agent`. A
  database from before members existed is migrated to the owner on start.

## Install

The env file `/home/receptionist-agent/.config/pell-bot/env` (mode 0600)
needs only `PELL_BOT_TOKEN=<BotFather token>`. The installer adds
`TELEGRAM_ALLOWED_USER_ID` (from Receptionist2's gateway env) and
`PELL_EXPECTED_USERNAME` (from Telegram `getMe`), runs the tests, and starts
`pell-bot.service`. Queue it through the deploy broker:

```bash
systemd-run --unit=pell-bot-install-$(date +%s) --collect --wait --pipe \
  /bin/bash /home/receptionist/repos/www/apps/pell-bot/deploy/install-pell-bot
```

Tests: `cd apps/pell-bot && python -m pytest`.

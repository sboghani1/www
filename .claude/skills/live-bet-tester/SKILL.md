---
name: live-bet-tester
description: Preview NBA or NFL halftime practice cards, import verified halftime quotes and run the standalone private Live Bet Tester watcher; no wagering or paid providers.
---

# Live Bet Tester

Use the [standalone operator guide](../../../apps/live-bet-tester/README.md);
run its `live-bet-tester` commands from `apps/live-bet-tester`. Use only the
private local DB selected by the operator. Do not start a bot or deploy a
service as part of a preview.

1. Identify sport, Eastern slate date and ESPN event ID with `slate`. For a
   no-network replay, use one of the bundled ESPN summaries in `examples`.
2. Start with `preview`. For recent NBA games prefer the existing local
   collector `captures.jsonl` **and raw gzip**. For either sport accept
   an operator-supplied genuine, timestamped halftime observation via
   `--manual`. Report the actual book, time, available and missing periods.
   Missing markets stay missing; do not use fixture, opening or closing
   prices, paid APIs, account credentials or proxies.
3. Use `import` for the chosen game/quote when asked to save it. For current
   games use `watch SPORT --date YYYYMMDD --once` to inspect one tick; start
   sustained watching only when requested. NBA follows the existing
   collector archive; NFL reads a free live feed during halftime. Stop on
   access denial. `settle` updates official results after games finish.
4. The separately launched, allowlisted Telegram bot supports `/live`,
   `/replay` and `/results`. If asked for a dry run, show the PNG and exact
   keyboard from `preview` instead. Do not send a Telegram message, ask for
   tokens, place a wager, or touch Mel or Bell.
   For group setup guidance, the owner uses `/allowgroup` in a private group
   and `/sharepractice` as a reply to the original photo in the bot DM.
   Group authorization alone does not post a card. Selections and Undo are
   scoped to each person, game and chat. Keep group keyboards blind:
   only current voters may open names and totals in the private results
   view for that game and group. Do not publish a roster in the group.
   Native Telegram polls are separate: an approved group poll must have a
   confirmed receipt. Use `native_current_votes` for its observed current
   picks, `native_poll_events` for the changes, and keep manual screenshot
   results separate from both native events and button ballots.
   For the **Choose a game** button or `/halftime`, use the
   [halftime-card workflow](../halftime-card/SKILL.md): only active games
   are listed, and requests after halftime still show just the first half.

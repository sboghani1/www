# Bell — decision helper bot

Private Telegram bot `@decision_helpers_bot` (display name **Bell**). Send it
voice notes about your NFL and NBA picks. For each voice note Bell asks, with
buttons, whether to **Parse** it or **Trash** the audio. Parsed notes produce
bets (only what you say you actually bet) and leans (every other view, however
confident). Leans are graded, reviewed, and learned from exactly like bets;
reviews and daily learnings also judge whether each bet's view was strong
enough to bet. Each game has one
decision per market family (side = moneyline/spread, and total). Sides you
moved off are kept as that decision's path, so flips can be analyzed. Bell only
confirms what it recorded; it doesn't send analysis on input notes. It follows
the BetOnline line until kickoff or tip-off, grades results from ESPN, and
reviews each decision quietly after the game. `/games` lists today's and
tomorrow's games, and tapping one gets Bell's opinion. Picks for games that already started in the last three days can be
logged late; they are marked `[logged after start]`, use the line you state
(or BetOnline's closing line, marked `[BetOnline close]`), and are graded on
the next sync.

## How it works

1. **Audio → text on the VPS.** Claude cannot take audio input, so Bell uses
   local [faster-whisper](https://github.com/SYSTRAN/faster-whisper)
   (`small.en`, CPU int8). It's free and audio never leaves the server. Voice notes,
   audio uploads (m4a/mp3/ogg), and audio documents are accepted, up to 20 MB.
   Plain text messages are treated as a transcript. The audio of every parsed
   note is kept in `/var/lib/decision-helper-bot/audio/<entry-id>.<ext>` and
   its exact transcript in `entries.transcript`, so notes can be reparsed (or
   re-transcribed) after a prompt or model change. Only **Trash** and
   **Remove** delete them.
2. **Text → picks with Claude.** The transcript and the candidate games (ESPN
   scoreboards from three days back through the next eight days, with
   BetOnline lines attached) are sent to Claude Code (`claude -p`, default
   `claude-opus-5-5`, medium effort). Claude returns strict JSON. Bell rejects
   any game or team that is not in the candidate list. Each game and family
   gets one `final` row, the position you ended on. Abandoned sides are
   stored with `role='superseded'`, and so are views replaced by a later
   note. Weighing the moneyline against the spread on the same team is one
   decision, with the alternative noted. You can send several notes per
   game. Each candidate game carries your prior views on it (earlier sides
   and notes), so "still on them" resolves to the right side. A note that
   discusses a game without taking a side is stored in `game_notes` as
   `context`. Explicitly passing on a side or total ("I'm going to pass")
   is stored in `passes`; it cancels your earlier views on that market (all
   become superseded, so the game has no position) until a later note takes
   a side again. A side or note sent after the game is graded becomes a
   `hindsight` note and is never counted as a decision. Reparsing a note
   clears its picks (graded ones too), passes, and attachments, then parses the saved
   transcript again with the note's original time, BetOnline lines, and only
   the views sent before it; new picks for finished games are re-graded from
   ESPN on the next sync.

   Two per-note corrections in `entries` survive reparses: `pregame=1` means
   the note holds views from before tip even though it was sent later (no
   `[logged after start]` mark), and `clarification` is extra speaker text
   (for example "I bet the Seahawks spread") that the parser trusts over the
   transcript. Views logged at or after tip have no closing-line value, since
   their line is the close.

   A side is saved as a spread unless you explicitly take the moneyline ("Jazz
   to win", "moneyline"/"ML"). The line is only a number you say you are
   taking; otherwise BetOnline's line is used. Your blind guess of the line
   ("they should be about -4.5", "assuming they're +3.5") is saved as
   `expected_line`, and your projected result ("win by about 10", "keep it
   within 8") as `my_line_low`/`my_line_high`, both in the selected team's
   spread terms (or total points). The reply shows them as
   `[you expected Wizards -4.5; BetOnline 7.5 more points]` and
   `[you project Wizards by 10]`. `number_edge` is the points by which your
   projected result favors the side at the BetOnline line it was saved with
   (negative: it favors the other side), and `line_vs_expected` is
   BetOnline's line minus your guess, a market read (trap or value) rather
   than an edge. You never need to look the line up. The saved reply flags a
   side your projection opposes (`⚠️ your projection favors Kings by 7.5 at
   this line`) or a zero gap. A lean tied to an assumed line ("if the spread
   is under 10, Suns cover"), or only a predicted winner ("Celtics 75%, win
   by about 10"), is saved on the side your projection favors at BetOnline's
   actual line, with a note in its reasoning. Numbers saved before
   `expected_line` existed were guesses of the line and were moved there.
   When you describe the expected line only in words ("small home
   favorites", "bigger than I thought"), the words are kept as
   `expected_line_words`, never converted to a number, and treated as a
   directional read separate from games with a stated spread. The saved reply
   then lists `❓ No expected spread heard` for each such side, so you can send
   an updated note with the number if you have one (the newest view wins).

   Tracked pickers' views you cite (follows, fades, switches, pool
   consensus) are kept in the reasoning and treated as evidence, not a flaw.
   Reviews, opinions, and learnings judge when those signals should override
   your view and track which ones have been right. Picker signals are
   sport-specific: NBA notes usually cite none, so NFL pickers are never
   applied to NBA games.

   **End-of-day summary.** At the end of a day, send a summary of the bets you
   actually placed and why, then tap **🧾 Parse as end of day** (or start a
   text message or voice note with "End of day summary"; a spoken one is
   still treated as a summary if you tap the plain Parse button). It is stored with
   `entries.mode='summary'` and parsed by a separate prompt in which every
   item is a placed bet (`commitment='pick'`) and becomes that game's final
   position. Earlier leans stay in the path as superseded, so reviews and
   daily learnings can judge whether the lean justified the bet. Summary bets
   count even for games already graded, are never marked as logged after
   start, and keep closing-line value. Line: the line you say; otherwise your
   latest lean's line and price on that side; otherwise BetOnline's
   (closing) line. A spoken price overrides. That day's learning is
   regenerated. Bell then asks about each recorded bet on that day's games
   that the summary did not mention: **✅ Still a bet** or **↩️ It was a
   lean**. The second button makes it a lean, adds a clarification to its
   note so a reparse agrees, and re-queues its review.
3. **Market tracking (no API credits).** Apart from the 1h-before-tip book
   check (10) and the bait board's BetOnline fallback (8), Bell never calls
   The Odds API. It reads the lines (Bovada
   since 2026-10-27; older text here calls them BetOnline) from the
   `nfl_games` / `nba_games` tabs of telegram-channel-forwarder's intake
   workbook (written by its
   `nfl-lines-fetcher` / `nba-lines-fetcher` timers), using the forwarder's
   Google service account. The line and price are saved when the pick is made,
   along with the BetOnline spread at that moment (the picked team's for a
   moneyline or spread, the favorite's for a total), shown as
   `[BetOnline spread Bulls +3.5]` and given to reviews and `/games` opinions.
   Lines are then re-read at T-24h, 6h, 1h, and 15 minutes after tip. The forwarder's
   last poll lands in a game's final 12 minutes, so that post-tip read is
   BetOnline's closing line. Picks are timestamped when the note was sent.
   A note parsed more than 10 minutes later (for example via `/reparse`) gets
   the line from the `*_line_snapshots` tab at that time, then the current line
   on the next sync. A spread or total noted before BetOnline posts takes the
   first line read after it posts.
4. **Results.** ESPN final scores grade each pick and compute closing-line
   value (points for spreads and totals, implied probability for moneylines).
   Superseded sides are graded too, as if kept, but only final positions
   count toward the record.
5. **Post-game review (silent).** One review per decision. Claude scores the
   process (1-5) using the full transcript of every note you sent about the
   game, the context notes, when you said them relative to the game, the path
   (e.g. `Pistons to win (WIN) → Celtics to win (LOSS)`), the result, and the
   market move, and flags biases. Reviews are stored, not sent. They feed
   `/stats` and the lessons used in `/games` opinions. `/stats` adds a "Changing sides" section: flips that
   helped or hurt, and first view vs. final position. There is no weekly report.
   Each review also sees the rules from the last three daily learnings.

## Claude subscription auth

Bell calls Claude through the same Claude subscription OAuth login as the
receptionist's Opus agent, not with API billing:

- The service runs as `receptionist-agent` with
  `HOME=/home/receptionist-agent`, so it shares `~/.claude/.credentials.json`
  and the optional `~/.claude/auth.env`.
- `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, and the
  Bedrock and Vertex switches are removed before every call. Claude Code would
  otherwise prefer them over the subscription.
- Calls are text-only: `--tools ""`, `--strict-mcp-config`,
  `--no-session-persistence`, and no permission bypass.
- If the login expires, Bell replies that Claude needs re-authentication. Run
  `/reauth` on the watchdog bot, the same as for the receptionist. Failed reviews
  retry automatically later.

6. **Opinions (`/games`).** Lists all of today's and tomorrow's (ET) NFL and
   NBA games with the BetOnline spread and total. Tapping a game sends Claude
   the current and opening lines, everything you said about the game, your
   record, flip history, bias flags, and recent review lessons. Bell replies
   with a critique of your view and its own call (play with the worst line
   worth taking, or pass), a confidence, and what would change it. Claude
   has no news or injury feed. It also sees the last three days of learnings
   (summary, what didn't work, rules to try).
7. **Daily learnings (silent).** At 9:00 ET each morning Bell studies the
   previous ET day: every game you talked about (picks, leans, passes, and
   context notes), the full transcripts, the BetOnline line and spread you
   got, your own number, the closing line, the final score with each side's
   actual margin (or total points), and the post-game reviews. Claude writes a
   summary, what worked and didn't, your number vs. BetOnline's, flips,
   calibration, the tracked pickers' signals against your number (a running
   tally of which were right), 1-3 rules to try, and whether earlier rules
   were followed.
   A day waits until all its picks are graded and reviewed, or 9 ET the
   following day at the latest. One day runs per sync tick, oldest first, so
   past days backfill automatically. Learnings are stored (not sent) and shown
   with `/learnings`.

8. **Bait tracker (`/bait`).** A separate log of NBA sides that look too
   easy to pass up, to learn which kinds of "easy" picks lose. `/bait` lists
   today's and tomorrow's NBA games (ET, in day sections) with the spread
   for both sides. A game Bovada hasn't posted yet (next-day lines post
   late; no row in the sheet) gets BetOnline's line instead, marked
   `· BetOnline`, until Bovada has one. BetOnline is read twice a day, at
   midnight, 3 PM and 8 PM Pacific (Odds API, `spreads,h2h`: 2 credits per
   read; BetOnline posts next-day lines between 3 PM and midnight),
   saved to `betonline-fallback.json` in the state dir so a restart reuses
   it, and read right away if the latest slot was missed. A failed read
   (a rejected key, an outage) logs one warning line and is retried after
   5 minutes, then 10, 20, ... up to hourly. Taps and boards
   never read it. Each
   bait row keeps the `book` its number came from; confirmations say
   `@ Bovada` or `@ BetOnline`, a BetOnline number keeps `@ BetOnline`
   everywhere it's shown, the Latest line check names the book when it
   differs from the one you took, and `/baitstats` adds "Book you took it
   at". A game Bovada posted and then pulled (a sheet row with no lines,
   often injury news) shows "off the board" with no buttons and never takes
   BetOnline's older number; its Latest line check says it is off the board
   and scheduled checks stay quiet until Bovada re-posts. Without the key, an
   unposted game shows "no line yet" with no buttons. NBA lines in the intake workbook come from
   Bovada since 2026-10-27 (the forwarder's `NBA_LINES_SOURCE`), polled every
   5 minutes, so bait screens say Bovada. Tap the tempting side to log it at the
   number on the button. A game with no spread is a pick'em, graded on the
   moneyline. The confirmation has optional reason tags (better stars, spread too big,
   spread too little, hot team, cold opponent, bad opponent, strong/weak at
   home, strong/weak on road, opponent injury news, rest advantage,
   scheduled loss for opponent, bounce-back; since 2026-11-17. Older "Star /
   big name" counts as better stars and "Opponent is bad" as bad opponent;
   "Home/road spot", "Injury news" and "Rest/schedule" stay on their baits as
   "(old)" tags because they don't say whose spot, injury or schedule), **✍️ Add a reason**, and **↩️ Undo &
   re-pick**: for a mis-tap, it deletes that bait (only the game's latest,
   before tip; checks restart from the number before it) and offers the
   game's sides again at the current number. A text or voice reply
   to the confirmation or the reason prompt is saved as the reason (voice is
   transcribed, and the audio is deleted). It never becomes a parsed note.
   A baited game's board button becomes **🔄 Latest line**: Bell shows
   whether the number moved since your last tap and offers both sides again
   at the current number ("taking the bait" again is a new row with its own
   line) or **🙅 Not tempted anymore**, which is graded as the side you
   dropped. Bait closes at tip. Bell also checks each baited game's line on a
   schedule: every 3 hours until 4 hours before tip (…10h, 7h), then 4h, 3h,
   2h, 1h, and 15 minutes before tip. When the side's spread has moved at
   least a full point from the last number you saw (your last tap, or the
   last alert), Bell sends the same Latest line prompt unasked. Smaller moves
   and juice changes stay quiet, and a new tap resets the baseline.
   The alert is asked as a guess first (🔼/🔽 which way did it move?) with
   the new number hidden; the answer shows ✅/❌, both numbers, and the
   take-again / 🙅 buttons (only spreads are compared: while Bovada shows just
   a moneyline, labelled "ML", there is no move), and is stored in `spread_guesses` with
   `source='bait'` (graded from the last number you saw, so a question
   replaced before you answered doesn't count its hidden number as seen).
   **Bovada only since 2026-12-09:** the Odds API key expired, so the
   BetOnline fallback and the BetOnline/Bovada/Hard Rock check below are off
   (the installer removes `DECISION_HELPER_ODDS_API_KEY`; Bell ignores any
   saved BetOnline read without a key). Unposted games show "no line yet"
   until Bovada posts them.
   **New bait:** when an NBA game in the next three ET days (today and the
   two after; `/bait` shows the same days) gets its
   first line (Bovada, or BetOnline before Bovada posts), Bell announces it
   once (🆕, table `bait_new_games`). Games are batched: the message goes out
   when no new game has appeared for 15 minutes, or an hour after the first,
   and lists the new games with their lines hidden (🙈) and a 👀 button per
   game: tapping it shows that game's line in place and turns the button into
   its two sides (the reveal time is kept in `revealed_at`); the other games
   stay hidden. Tapping a side removes only that game's buttons. Reveals are
   one shared state: `/bait` also shows "🙈 line hidden" with a 👀 button
   (and 👀 Reveal all) for every open game not yet revealed or baited, and a
   reveal in either place shows the line in both. Games announced before
   lines were hidden count as revealed. Baited, started and pulled games are skipped;
   games found during quiet hours go out at 9 AM. The first run after an
   install records the games already posted without announcing them.
   **Spread change guesses:** a game whose line you revealed but didn't
   bait is watched (`line_watch`, the favorite's spread you last saw). When
   it moves a full point or more, Bell asks 🔮 which way it moved (🔼 toward the favorite / 🔽
   toward the other team) before showing the number, and records the guess
   with both numbers (`spread_guesses`). It keeps asking while the line keeps
   moving (checks every 3 hours, hourly in the last 4); a newer move replaces
   an unanswered question. After an answer Bell shows the new number and both
   sides, plus **↩️ Misclick**, which switches the answer once within 30
   minutes; switched answers are flagged (`misclick`) and counted in
   `/baitstats`. Thirty minutes before tip, games with an answered guess get one ⏳
   last chance to take the bait at the current number. Baiting a game stops
   its questions; games revealed before this existed start from Bovada's line
   at the reveal. `/baitstats` adds the guess record.
   **Pacing:** unprompted bait messages (alerts, 🔮, ⏳, 🆕, 👥, ⚖️, ☀️) go
   through a queue (`bait_outbox`) that the 1-minute job drains one message
   at a time, at least 5 minutes apart, earliest tip-off first. A newer
   message for the same game and kind replaces an unsent one, and a message
   whose game tipped before its turn is dropped.
   **Quiet hours, 11 PM–9 AM Pacific:** no bait messages at all (line
   alerts, 👥 Picks updates, ⚖️ book divergences); checks keep running
   without moving the baseline. At 9 AM one ☀️ catch-up lists each baited
   game whose side moved a full point since your last number, with its
   overnight path from the forwarder's line snapshots (`overnight -5.5 → -6
   → -7`), the current number and that game's 🎣/🙅 buttons, plus Trapp &
   Cowboy picks that arrived overnight. It is sent once a day (marker
   `bait-morning.json` in the state dir) and skipped when Bell restarts more
   than 3 hours after 9 AM. Tapping one game's button removes only that
   game's buttons from a message. Unprompted bait messages (line alerts,
   the catch-up, 👥 picker updates, ⚖️ divergences) are recorded as sent
   before sending and never retried: Telegram can deliver a message and
   still time out the reply, which once repeated one alert six times. Bell's
   Telegram timeouts are 30 s instead of the library's 5 s. After tip Bell saves the closing
   number for the side, and ESPN grades it. `/baitstats` shows records for
   first looks vs. re-takes (better number, chased a worse number, switched
   sides), favorite/underdog by spread size, home/away, whether the market
   moved toward or away from the bait by tip, each tag, with/without a
   written reason, and how passes would have done, plus the latest graded
   bait with their reasons. Baits live in the `baits` table (every tap keeps
   both sides' spreads, moneylines, and the total in `lines_json`). They are
   separate from picks and leans and don't feed reviews, opinions, or
   learnings.

9. **Trapp & Cowboy next to your bait.** The `nba-channel-intake.timer`
   (02, 08, 12, 16 and 19:00 ET) parses Doc's Sports' public daily NBA show
   with Craig Trapp and Indian Cowboy (plus Cowboy's free single-game videos;
   the members-only "YouTube Premium" ones can't be fetched) into the
   forwarder's opinion store, then exports both pickers' latest pregame
   full-game sides and totals to `/var/lib/decision-helper-bot/picker-picks.json`.
   See `apps/nfl-audio-parser/README.md` for how the intake works. Nothing
   about them shows before you tap: each bait confirmation and 🔄 Latest line
   message ends with where each one stands on that game (🤝 same side,
   ⚔️ opposite side, ➖ no side pick with their total if any, ⏳ that day's show
   isn't parsed yet). When their picks on a baited game arrive or change
   before tip, Bell sends one 👥 Picks update. A picker's side pick also
   shows their record on that team and against its opponent, from their
   finished full-game side picks in the export graded against ESPN finals
   (`picker_grades`; totals, conditional picks and spreads without a number
   are not graded). `/baitstats` adds "vs Trapp &
   Cowboy": your final position per game (its last bait row, when it's a
   take) graded by where each stood, and whether both were with you, both
   against you, or split.

10. **BetOnline vs Bovada and Hard Rock (1h before tip; off since 2026-12-09,
    no Odds API key).** With the bait
    board's BetOnline fallback (8), Bell's only Odds API use, testing whether BetOnline points at the winning side when it
    disagrees with recreational books. 60 minutes before every NBA tip, one
    call (`bookmakers=betonlineag,bovada,hardrockbet`, spreads only: 1
    credit, and a call that returns no games is free) snapshots all three
    books into `book_checks`. Games tipping together share a call; a game the
    books have pulled, or a call that fails (one warning line), is retried
    every 5 minutes until tip. A divergence is
    BetOnline's spread a full point or more off Bovada or Hard Rock with the
    juice on that side within 2.5 points of implied probability (about 10
    cents). A bigger juice gap can make a different number the same price, so
    it doesn't count, and neither does a game where the two books disagree
    about which way BetOnline leans. BetOnline's side is the one it prices
    more expensively. Every game is recorded and graded at the softer number
    (the one you could bet) and at BetOnline's. Bell only messages (⚖️) when a
    baited game diverges. `/baitstats` adds the record of BetOnline's side and
    of your bait with or against it. The key is the forwarder guesser's
    `ODDS_API_KEY`, which the installer copies into
    `DECISION_HELPER_ODDS_API_KEY`; without it the check is off.

## Bot commands

- `/games` - today's and tomorrow's games; tap one for Bell's opinion
- `/recent` - the 10 newest picks and leans with status
- `/stats` - all decisions (bets and leans), then bets only: record, Brier
  calibration, process score, CLV, and top bias flags
- `/learnings [YYYY-MM-DD]` - the latest (or that ET day's) daily learnings
- `/reparse` - re-run parsing on the latest saved transcript, or reply
  `/reparse` to any of your voice/text notes to reparse that one (graded
  notes included; keeps the note's original time and line)
- `/void <id-prefix>` - drop a mis-parsed open pick
- `/bait` - the day's NBA lines; tap the side that looks too easy
- `/baitstats` - which kinds of bait win and lose
- **🔁 Reparse** (button on each saved note) - same as replying `/reparse`
- **🗑 Remove this note** (button on each saved note) - deletes that note's
  picks/leans (even graded ones), attached game notes, transcript, and audio
  so you can resend what you meant; an earlier view of the game becomes final
  again
- `/help`

## Setup

1. In BotFather, create `@decision_helpers_bot`, then `/setname` → `Bell`.
2. Install or update (from the receptionist host):

   ```bash
   systemd-run --unit=decision-helper-bot-install-$(date +%s) --collect --wait --pipe \
     /bin/bash /home/receptionist/repos/www/apps/decision-helper-bot/deploy/install-decision-helper-bot
   ```

   The installer:
   - checks that `claude auth status` shows a subscription login
   - builds a release under `/opt/decision-helper-bot`
   - runs the tests
   - pre-downloads the Whisper model
   - makes one real Claude subscription smoke call before switching releases
3. Configure once, interactively:

   ```bash
   sudo /usr/local/sbin/configure-decision-helper-bot
   ```

   It prompts for the BotFather token without echoing it (re-runs keep the
   existing token). It reuses Receptionist2's allowlisted Telegram user ID and
   copies `GOOGLE_CREDENTIALS` plus the intake sheet ID
   (`DECISION_HELPER_LINES_SHEET_ID`) from `/home/forwarder/app/.env`, then
   enables the service. The installer runs it automatically when an older env
   file lacks the sheet settings.

Optional environment overrides (in
`/home/receptionist-agent/.config/decision-helper-bot/env`):
- `DECISION_HELPER_CLAUDE_MODEL`
- `DECISION_HELPER_CLAUDE_EFFORT`
- `DECISION_HELPER_WHISPER_MODEL`
- `DECISION_HELPER_SYNC_INTERVAL_SECONDS`

## Tests

```bash
cd apps/decision-helper-bot && python -m pytest
```

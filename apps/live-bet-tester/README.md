# Live Bet Tester

Private NBA/NFL halftime practice in Telegram. `/live` lists fresh
captured cards; `/replay` shows completed games as they stood at halftime.
Open a game for a phone-sized PNG, a short score explanation and the available
**full-game** and **second-half-only** spreads/totals. Tap one priced side or
Pass. `/results` shows the last ten choices with the score for the period
actually graded. There is no wagering, bankroll, payment, paid data provider,
Sheet, LLM or dependency on another Telegram bot.

The **Scoring Summary** shows Q1, Q2 and halftime points for each team,
plus the combined total. **Team Stats** compares first-half values side by
side. Green marks higher yardage or shooting efficiency, but **fewer** sacks
taken and turnovers lost. Ties and a shooting comparison with no attempts
on either side stay gray.

## Local setup and no-send preview

### On-demand game picker

In Telegram, tap **Menu → /halftime (Choose a game)** or tap **Choose a game**
on the bot's `/start`, `/help`, or previous image. The menu combines live NBA
and NFL scoreboards, including games continuing past midnight Eastern. Tap
a matchup to get a wide PNG **in that chat only**. No poll, wager, schedule,
or cross-chat share is created. Available in the owner's DM and previously
authorized private groups. Refresh the list if a game has finished.

In Q1/Q2 the image says **First half so far**; before Q2 starts its cells
are blank. At halftime the bot can save a verified observation in
`first-half-cache/` next to the configured DB. In Q3/Q4/OT it uses that
event's matching halftime observation, or rebuilds Q1/Q2 from the play log
and official quarter scores. It does not show later scores or use a later
player box or sportsbook price as halftime data. Rebuilt player lines are
labeled as such; missing or unverifiable fields are shown as unavailable.
The card itself is on demand. While games are in progress, the running bot also
freezes every game's halftime snapshot once a minute during the break, so a card
first opened in Q3/Q4 still carries the halftime line. When DraftKings shows its
live line as OFF on ESPN, the snapshot uses Bovada's live full-game spread/total
for the same matchup instead, labeled **Bovada live** on the card. A
refresh that finds no line never replaces one already captured during that break.
The card also shows the pregame **closing line** (DraftKings' closing
spread, which ESPN keeps beside the live one), so a voter sees who was favored.
It is left out when ESPN has no closing spread for the game.

NBA side panels show starters and bench players with minutes, points, rebounds,
assists, shooting splits, and turnovers. NBA season averages are through the
previous Eastern game day, excluding the non-standings NBA Cup championship.
First-half averages have no rank or sample-size suffix. **Full game rank**
compares all 30 teams on season shooting percentage (FG, 3PT, 2PT, FT) or
fewest team turnovers per game. Ties share a rank; no rank is shown if league
coverage is incomplete. League totals/ranks are cached per season and cutoff.
Picker cards and saved poll descriptions show capture times in US Eastern
time (EST/EDT); already issued photos and poll drafts stay frozen.
Cold loads may take longer; compact historical facts
are reused on subsequent cards. NFL side panels show first-half drives and
their outcomes. For the same flow without Telegram:

```sh
live-bet-tester games
live-bet-tester first-half-card nba EVENT_ID --out /tmp/first-half.png
```

### Install and preview examples

From `apps/live-bet-tester` with Python 3.11+:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
. .venv/bin/activate
python -m pytest -q
scripts/preview-recent-halves /tmp/half-cards
```

`preview` prints the exact caption/buttons and writes only the requested PNG.
It never opens the bot or its database. The two bundled ESPN replays need
neither network nor credentials: Washington 49 at Brooklyn 51 (NBA; 5 vs 10
made threes), Miami 7 at Green Bay 14 (NFL; 110 vs 185 drive yards),
December 20, 2026. **Neither has a verified book quote bundled.** They can
be browsed as stats-only replays, without a pick. Sources: [examples](examples/README.md).

```sh
mkdir -p data
export LIVE_BET_DB="$PWD/data/practice.sqlite3"
live-bet-tester import nba 401910149 --summary examples/nba-401910149.json
live-bet-tester import nfl 401873133 --summary examples/nfl-401873133.json

# Test teams and invented TEST FIXTURE prices, never a historical book line:
live-bet-tester preview nba 900000001 --summary tests/fixtures/synthetic-summary.json \
  --manual tests/fixtures/synthetic-quotes.json --out /tmp/fixture-card.png
```

The offline Telegram-handler test exercises opening a replay, receiving the
PNG/keyboard, locking one side, grading and a duplicate tap. Fixture files
are rejected by `import`. For another past game, `slate nba --date YYYYMMDD`
or `slate nfl --date YYYYMMDD` finds the ESPN ID; `preview SPORT ID --out
FILE.png` and `import SPORT ID` fetch its public summary when `--summary` is
omitted. `import` with no prices never invents a market.

## Bring actual quotes to a replay

**Existing NBA captures (preferred).** On an authorized local copy of an
[nba-live-odds](../nba-live-odds/README.md) date directory, keep
`captures.jsonl` and the matching `raw/bovada_<stamp>.json.gz` together.
Import per ESPN ID, for example:

```sh
live-bet-tester import nba 401910149 \
  --archive /var/lib/nba-live-odds/nba/20261220/captures.jsonl
```

This example needs a real archive; success for this particular event is not
assumed. Import prefers the newest **verified** observation. The raw live
event must match league, teams, tip and collector event ID. The ESPN score
must match halftime, the timestamp must be inside the break, the feed update
must be recent, and both sides of each main market must be open and priced.
Q1, pregame, late Q3, flagged stale lines, ambiguous duplicates and suspended
markets are not substitutes. See CLI warnings for rejected observations.

**Manual import (either sport).** Transcribe an actual open halftime quote
from an operator-owned timestamped record or a permitted free source.
`tests/fixtures/synthetic-quotes.json` illustrates the JSON shape, **not**
values to reuse. Create a separate JSON file recording the actual book,
sport, event, `away_home` ESPN abbreviations, `checkpoint: "halftime"`,
timezone-qualified `captured_at`, and `evidence` identifying the original
observation (for example a local receipt filename; no account details).
For each offered market give `period` (`game`/`2h`), `market`
(`spread`/`total`), `status: "open"`, the book's boolean `include_ot` rule,
and two `outcomes` with signed lines and American prices. Use away/home or
over/under. Omit unobserved markets; do not copy the fixture flag, infer a
line from the score, or use a closing line. The operator attests the
observation; the importer checks its identity and timing, not the contents
of a receipt.

```sh
live-bet-tester preview nfl 401873133 --manual /path/to/observed.json --out /tmp/replay.png
live-bet-tester import nfl 401873133 --manual /path/to/observed.json
```

## This week's live flow

1. Preview the free schedules. For December 25, 2026, ESPN listed five NBA
   games (starting SA at NY) and three NFL games (starting GB at CHI).
   Dates are slates in US/Eastern; printed starts and quotes are UTC.

   ```sh
   live-bet-tester slate nba --date 20261225
   live-bet-tester slate nfl --date 20261225
   live-bet-tester watch nfl --date 20261225 --once
   ```

2. Run one watcher per sport/date in the same private DB. Without `--once`
   it polls every 60s until the slate is over; without `--date` it chooses
   today's Eastern slate at startup. Run during the games, not a week in
   advance. **The watcher never sends Telegram messages.**

   ```sh
   live-bet-tester watch nfl --date 20261225
   # Separate process, where the normal NBA collector's output is readable:
   live-bet-tester watch nba --date 20261225 --nba-root /var/lib/nba-live-odds
   ```

   NBA reads the existing collector's files without changing or starting
   it. If that collector is not running, there are no automatic NBA
   prices. NFL reads the public Bovada `football?lang=en&liveOnly=true`
   feed only during confirmed ESPN halftime, once per poll for the whole
   slate. A current event modification is required to reject stale replies.
   Both watchers stop on access/rate denials; do not bypass them. The NFL
   feed returned **HTTP 403 on the development host**; NFL capture parsing
   and settlement were exercised offline, not verified against a live book
   here. A fresh genuine manual observation can be imported at halftime
   instead; it needs the public ESPN summary or a current saved copy.

3. **Only when ready for actual private Telegram use**, configure a dedicated
   bot independently. Set `LIVE_BET_BOT_USERNAME`
   (checked against Telegram at startup), `LIVE_BET_USER_ID` (positive
   allowlisted Telegram user ID) and `LIVE_BET_DB` in a private environment.
   On macOS, run `live-bet-tester keychain-setup YOUR_BOT_USERNAME` once.
   Enter the replacement token only at its hidden prompt. Enrollment verifies
   the username via Telegram, saves a generic password (service `live-bet-tester`,
   account the lowercase bot username) in the current user's login Keychain,
   then reads it back. It does not send a message or start a poller. Subsequent
   starts read it directly; no token on the command line or in a file. A locked
   Keychain may require a macOS unlock. To rotate, explicitly rerun enrollment
   with `--replace`. Existing env-based setups, including Linux, use
   `LIVE_BET_BOT_TOKEN`; leave that variable unset to use Keychain on macOS.
   Do not reuse Mel/Bell tokens or paste credentials into chat or this repo.
   In a separate process with the same DB:

   ```sh
   live-bet-tester bot
   ```

   In the owner's private DM use `/live`, `/replay`, `/results`. Those commands
   remain DM-only. Private groups can receive explicitly shared two-option
   practice photos as described below. There are no automatic
   pushes. A live offer expires after two minutes or on replacement; a live
   tap rechecks ESPN halftime. Outages, missing captures and gaps between
   collector polls may correctly yield an empty board. If a watcher stopped
   before a final, refresh locally with `live-bet-tester settle`.

### One private photo with two choices and Undo

For an explicitly approved practice image, caption and button labels, start
the dedicated poller with `live-bet-tester bot --send-practice PNG CAPTION
OPTION_1 OPTION_2` (quote each text argument). The recipient must already
have started the bot in private. Do not start a second poller for the token.
This sends one photo; tapping either option marks it, and **Undo** clears the
selection on that same message. No score is revealed or graded. Leave the
poller running for taps. On restart, use plain `bot` with the same DB.
The sender reserves each image before delivery. If delivery is uncertain,
check the private chat; do not resend automatically or use another DB.

### Share the two-option photo with a private group

1. Create a private Telegram **group**, add the intended people yourself,
   then add the dedicated bot. The bot does not find contacts, invite anyone,
   or post merely because it was added. Broadcast channels and public groups
   cannot be destinations. Channel-linked discussion groups are denied by
   default. One non-public discussion group per bot/owner can be explicitly
   authorized locally by pinning both its verified numeric group ID and its
   current linked channel ID. `/allowgroup` alone cannot create that exception.
   The bot checks the pair on use and never treats the linked channel as an
   authorized destination. `/disallowgroup` revokes the exception too.
2. As the configured owner (`LIVE_BET_USER_ID`), send `/allowgroup@YourBot`
   **in that group**, from your personal account. The bot replies with the
   numeric group ID and tells members what a tap records. Use
   `/disallowgroup@YourBot` there to stop further sends and taps.
3. In the owner's **DM with the bot**, reply to its original delivered photo
   with `/sharepractice GROUP_ID SPORT:EVENT_ID`, e.g. use `nfl:401873139` for
   Patriots–Chiefs. Check the group ID, image, caption, and options before
   issuing that command: it posts the photo to that group. No new token or
   poller is needed. Authorizing a second group is a separate action.

The bot binds the original photo to that game and keeps the existing DM pick.
For each game, each responder has **one active choice per chat**: selecting
the other side updates it, and Undo clears only that user's choice in that
chat. **Group buttons never show counts, checkmarks, or names.** The picker
gets a brief acknowledgement without a modal. **View results privately**
opens a DM with the bot (tap Start if Telegram prompts). The bot shows the
counts and names for each option only if the requester still has a vote on
that exact card in that group and Telegram confirms current membership.
A copied link, a DM vote, or a vote in another group or game does not grant
access. If Telegram cannot confirm membership, no list is returned
(`getChatMember` for other users is only guaranteed when the bot is an admin).
Undo removes the entry and prevents future reads until the user votes again;
it cannot take back a list already seen.

The group keyboard discloses name sharing before a tap. Only votes cast on
that keyboard store the voter's Telegram display name; earlier votes count
as anonymous until their owners tap again. No member list is fetched. When
upgrading a count-only card, use `bot --refresh-group-card GROUP_ID SPORT:EVENT_ID`
to remove old counts immediately without reposting; otherwise the first tap
on a legacy button replaces that group's keyboard and stays anonymous.
`practice_ballots` stores the user and chat IDs, game, photo, active option
and last pick time (UTC). DM votes store no display name. Older DM picks
had no recorded time and keep a null timestamp until changed. This is not
a history of every tap. `/results` is still for
the graded DM flow, not these ungraded group polls. Each game is sent at
most once per group, including uncertain attempts.

### Native Telegram polls and raw answers

On a **new game-picker card in the owner's DM**, tap **Send to [group]**
to review the exact question and two options (teams, full-game spreads and
American prices) **on the same photo**. The question is one line, such as
"🏈 Halftime: Ravens 17, Bengals 17 · Bengals -6 live", and the poll carries no
other text: the closing line, the book and the capture time are on the photo and
stay with the saved draft, which the review shows as **Not in the poll**. Tap
**Confirm send**
to post one official Telegram photo poll to the discussion group, or **Cancel**
to return to the card. Captured prices and photo are frozen at card generation:
they are not re-fetched on confirmation. Both spreads must be verified at
halftime; a Q1/Q2 partial or a late reconstruction without those quotes cannot
be posted as a spread poll. The group sees inline poll results, with revoting
enabled. Only the owner DM has the send control, and a repeat confirmation
cannot post a second poll for the same group/game.

To configure the button locally, after the group and its channel link have
already been explicitly authorized, use `live-bet-tester picker-poll-target
CHAT_ID "Exact group title"` with the regular bot's environment and DB. This
verifies and stores the numerical target, not a destination chosen by name.
Revoking group authorization also invalidates the button and pending reviews.
Configuration and restart alone never send a poll.

With the regular bot running, use `live-bet-tester send-poll CHAT_ID SPORT:EVENT_ID
PNG QUESTION DESCRIPTION OPTION_1 OPTION_2` only after approval of the exact
group, image and text. Quote each text argument. This sends a **non-anonymous,
single-choice** poll with a photo and revoting enabled; it never launches another
poller. Disclose visible votes and local tracking in the approved description.
It reserves the send before calling Telegram. Never retry uncertain delivery.

The bot subscribes to `poll_answer` and records changes for confirmed poll
receipts in authorized groups. `native_poll_events` stores Telegram update IDs,
the responding **user or chat** ID and display name, the zero-based selected
option (`NULL` for a retraction), and UTC receipt time, not an invented cast
time. `native_current_votes` returns only the latest active choice per identity
and poll, with its originating group and game. Join `native_practice_polls` for
the exact option labels (`options` JSON in sending order). A vote on behalf of
a chat is attributed to the chat, never guessed to be an individual. No native
answers are mixed with the older button ballots.

Turning on tracking does not backfill earlier votes. Historical owner-supplied
screenshots and corrections may be recorded separately in `native_reported_votes`
with their provenance and displayed times; they do **not** supply Telegram voter
IDs and must not be added to the live tally. None of these records belong in Git.

## Running on the server

`deploy/` runs the `bot` poller as the systemd unit `live-bet-tester.service`
(user `receptionist-agent`, state in `/var/lib/live-bet-tester`, database
`live-bet.sqlite3` with `first-half-cache/` beside it). Linux has no Keychain:
the token, bot username and owner ID live in the root-only
`/etc/live-bet-tester/env`. Only one poller may use the token at a time, so
stop any other copy before starting this one.

ESPN can refuse `site.api.espn.com` to a server (HTTP 403) while
`site.web.api.espn.com` serves the same JSON; `espn()` falls back to the
mirror on a 403 and retries the main host after ten minutes.

All steps run as root with
`/bin/bash apps/live-bet-tester/deploy/install-live-bet-tester` from the
`www` checkout:

- no option: build and test a release, install the unit. A stopped bot stays
  stopped; a running bot is restarted onto the new release.
- `--configure BOT_USERNAME USER_ID`: token from stdin or a hidden prompt,
  checked with Telegram `getMe`; never on the command line.
- `--import-state`: a tar.gz on stdin with `live-bet.sqlite3` (made with
  `sqlite3 DB ".backup FILE"` after the old poller stopped) and optionally
  `first-half-cache/`. Refused unless the service manager confirms the bot is
  stopped. It checks integrity, prints row counts (including both linked-group
  authorization and picker target), and moves existing state aside.
- `--start`: enable and start a stopped bot. After 30 seconds, inspect this
  invocation's journal. If it reports another poller, its journal can't be
  read, or this invocation didn't stay up, stop and disable the unit. This is
  a startup check, not continuous conflict monitoring. After successful
  cutover, systemd retries failures every 15 seconds without a boot-time cap.

## Data and grading

- The prompt receives only quarter-one/two scores, names and first-half
  statistics. NBA field goals and free throws are **made/attempted** from
  first-half shooting plays, including team heaves, with makes reconciled
  to the score. NFL drive yards and offensive plays use first-half drives.
  Gross passing yards (no sack deduction), rushing yards, sacks taken and
  interceptions thrown plus fumbles lost use ESPN's *point-in-time* team
  totals at first-half plays, not the final box score. Online reads use the
  public ESPN Core API; an offline summary needs those snapshots embedded
  (as in the NFL example) for those rows. Missing figures are omitted.
  Reimport to refresh an old stats-only card; priced cards stay frozen.
  No game story, prediction, final, Q3 play, or full-game
  aggregate goes into the replay card.
- Separate SQLite records store immutable quote cards, the cards issued to
  the private user, one choice per game, and official final/period scores.
  At a final, settle the chosen signed handicap or over/under line exactly;
  equality is a push. Pass is ungraded. Second-half scoring subtracts the
  official halftime score, not the original lead twice. Bovada's
  [game segment rules](https://www.bovada.lv/help/sports-faq/game-segments)
  include OT for its main second-half markets. Manual observations must give
  their own OT rule.
- Use a private local DB per operator. No Telegram/network activity occurs
  during offline tests or previews with `--summary`; no production service
  or deployment is configured.

---
name: halftime-card
description: Choose an in-progress NBA or NFL game and render its wide first-half card, including when requested in the second half or overtime.
---

# On-demand first-half card

In the dedicated Live Bet Tester Telegram bot, tap **Menu → /halftime (Choose
a game)** or the **Choose a game** button on `/start`, `/help`, or a previous
card. Select a matchup. The bot replies to the requesting chat only, in the
owner DM or a previously authorized private group. No poll or wager is created.

If the owner wants to share a generated DM card, **Send to [configured group]**
previews the native photo poll; only **Confirm send** posts it. The destination
must be the separately configured, authorized numeric discussion group. Use
only the two verified halftime full-game spreads printed on that same image;
do not use a later price or a calculated second-half equivalent.

For the same local workflow, from `apps/live-bet-tester` use the installed
`live-bet-tester games` command to find the live event, then
`live-bet-tester first-half-card SPORT EVENT --out OUTPUT.png`. Use the
same `LIVE_BET_DB` location as the bot if reusing its cached halftime
observations. Do not launch another poller.

Show only Q1/Q2: a partial card before halftime, or the frozen halftime card
or a first-half-only reconstruction afterward. Never substitute second-half
player totals, prices, or plays. All sportsbook quotes must identify their
observation period; a missing halftime quote stays missing. NBA side panels
list starters and reserves; NFL panels list drives. Before-tip NBA season
averages are distinct from game statistics. Report unavailable fields rather
than improvising. Finished and scheduled games are not picker candidates.

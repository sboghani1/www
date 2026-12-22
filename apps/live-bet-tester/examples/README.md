# Offline replay inputs

`nba-401910149.json` (Washington at Brooklyn) and `nfl-401873133.json`
(Miami at Green Bay) are compact **real ESPN facts** for December 20, 2026.
They retain the event header, quarter scores, and only the play/drive
fields used for the halftime card or period-boundary verification. Final
scores are for settlement, not prompt content. No odds are included.

NBA includes missed shots as well as makes. NFL `teamParticipants[].pointInTime`
contains only the needed cumulative figures from the public ESPN Core API:
`.../v2/sports/football/leagues/nfl/events/401873133/competitions/401873133/plays/{play}/teams/{team}/statistics/1`
on `sports.core.api.espn.com`. Miami's last offensive snapshot is play
`4018731331916` (team `15`); Green Bay's is `4018731331973` (team `9`).
These are first-half observations, not reconstructed final totals.

Sources retrieved December 22, 2026:

- https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=401910149
- https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary?event=401873133

`tests/fixtures/` is different: its teams, game and prices are invented
solely to exercise the decision flow offline. They are not historical markets.

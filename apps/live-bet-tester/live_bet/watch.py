"""One slate at a time: consume existing NBA captures or read the free NFL feed."""
import logging
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError

from .espn import break_window, completed, espn, final_score, get_json, half, halftime, nfl_snapshot, stamp
from .markets import archive_rows, archived, bovada, matches, verify_time
from .store import LIVE_SECONDS

log = logging.getLogger(__name__)
FEED = "https://www.bovada.lv/services/sports/event/v2/events/A/description/football"


def nfl_events():
    blocks = get_json(FEED, lang="en", liveOnly="true")
    if not isinstance(blocks, list):
        raise ValueError("unexpected Bovada response; expected league blocks")
    return [e for b in blocks if b["path"][0]["link"] == "/football/nfl" for e in b["events"]]


def load_summary(sport, event):
    return espn(sport, "summary", event=event)


def settle(store, sport, event, summary):
    h = half(summary, sport, event, fetch_nfl=nfl_snapshot)
    final = final_score(summary)
    if final:
        store.save(h, final=final, window=break_window(summary, sport))
    return bool(final)


def tick(store, sport, date, archive):
    events = espn(sport, "scoreboard", dates=date)["events"]
    pending = {event for s, event in store.unsettled() if s == sport}
    breaks = []
    for event in events:
        event_id, status = event["id"], event["status"]
        if halftime(status):
            breaks.append(event_id)
        else:
            store.unlist(sport, event_id)
            if completed(status) and event_id in pending:
                settle(store, sport, event_id, load_summary(sport, event_id))
    done = all(e["status"]["type"]["state"] == "post" for e in events)
    if not breaks:
        return [], done
    if sport == "nba":
        rows = archive_rows(archive)
    else:
        book = nfl_events()  # One read covers every game at half.
        observed = datetime.now(UTC)
    saved = []
    for event in breaks:
        try:
            summary = load_summary(sport, event)
            if not halftime(summary["header"]["competitions"][0]["status"]):
                raise ValueError("summary does not confirm halftime")
            h = half(summary, sport, event)
            now = datetime.now(UTC)
            if sport == "nba":
                if event not in rows:
                    raise ValueError("no NBA halftime capture yet")
                cap = archived(archive, rows[event][0], summary, h, now)
            else:
                hits = [e for e in book if matches(e, h)]
                if len(hits) != 1:
                    raise ValueError("no unique matching live NFL event")
                # Do not stamp a stale CDN copy as a new halftime offer.
                modified = datetime.fromtimestamp(int(hits[0]["lastModified"]) / 1000, UTC)
                verify_time(summary, h, modified, now)
                if abs(observed - modified) > timedelta(seconds=LIVE_SECONDS):
                    raise ValueError("stale Bovada event")
                verify_time(summary, h, observed, now)
                cap = bovada(hits[0], h, observed)
            fresh = (now - stamp(cap.at)).total_seconds() < LIVE_SECONDS
            saved.append(store.save(h, cap, live=fresh))
            if not fresh:
                store.unlist(sport, event)
        except (ValueError, KeyError, IndexError, OSError) as exc:
            store.unlist(sport, event)
            if isinstance(exc, HTTPError) and exc.code in (401, 403, 429):
                raise
            log.warning("%s %s: no live card: %s", sport.upper(), event, exc)
    return saved, done

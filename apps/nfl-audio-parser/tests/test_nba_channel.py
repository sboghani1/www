from __future__ import annotations

from datetime import UTC, date, datetime

from nfl_audio_parser.nba_channel import (
    CHANNELS,
    build_payload,
    candidate_schedule,
    classify,
    parse_json_object,
    quote_evidence,
    title_date,
    validate_payload,
)

CHANNEL = CHANNELS["docs-sports"]


def entry(title: str, availability: str | None = None) -> dict:
    return {"id": "abc123", "title": title, "availability": availability}


def test_title_date_reads_numeric_and_spelled_dates() -> None:
    assert title_date("Monday NBA Picks - 11/9/26 l Craig Trapp", 2026) == date(2026, 11, 9)
    assert title_date(
        "Wednesday NBA Picks Pacers vs. Pelicans, Indian Cowboy Picks, October 21th, 2026",
        2026,
    ) == date(2026, 10, 21)
    assert title_date("Sunday NBA Picks, Indian Cowboy Picks, November 8th", 2026) == date(2026, 11, 8)
    assert title_date("NBA Picks today", 2026) is None


def test_classify_keeps_public_nba_shows_naming_the_pickers() -> None:
    both = classify(
        CHANNEL,
        entry("Monday NBA Picks - 11/9/26 l Craig Trapp & Indian Cowboy NBA Picks"),
        2026,
    )
    assert both is not None
    assert both.pickers == ("Craig Trapp", "Indian Cowboy")
    assert both.program_name == "Doc's Sports Craig Trapp & Indian Cowboy NBA Picks"
    assert both.title_date == date(2026, 11, 9)
    assert len(both.reference_hash) == 64
    cowboy = classify(
        CHANNEL,
        entry("Sunday NBA Picks Pelicans vs. Clippers, Indian Cowboy Picks Predictions, November 8th"),
        2026,
    )
    assert cowboy is not None
    assert cowboy.program_name == "Doc's Sports Indian Cowboy NBA Picks"


def test_classify_skips_members_only_other_sports_and_preseason() -> None:
    skipped = [
        entry("Indian Cowboy Youtube Premium Monday NBA Picks, November 9th"),
        entry("Monday NBA Picks - 11/9/26 l Craig Trapp", availability="subscriber_only"),
        entry("Atlanta @ Golden State - WNBA Finals Picks - 10/31/26 l Craig Trapp & Indian Cowboy"),
        entry("Friday NBA Preseason Picks - 10/16/26 l Craig Trapp"),
        entry("Monday NCAA Basketball Picks - 11/9/26 l Craig Trapp & Indian Cowboy"),
        entry("Grizzlies vs Raptors Prediction | NBA Picks Monday 11/9/26 | Nick Menken"),
    ]
    assert all(classify(CHANNEL, item, 2026) is None for item in skipped)


def game(event_id: str, commence: str, away: str, home: str) -> dict:
    return {
        "event_id": event_id,
        "sport": "nba",
        "commence_time_utc": commence,
        "away_team": away,
        "home_team": home,
        "status": "scheduled",
    }


def test_candidate_schedule_drops_games_that_started_before_publishing() -> None:
    candidate = classify(CHANNEL, entry("Monday NBA Picks - 11/9/26 l Craig Trapp"), 2026)
    slates = {
        date(2026, 11, 9): [game("1", "2026-11-10T00:30:00Z", "Memphis Grizzlies", "Toronto Raptors")],
        date(2026, 11, 8): [game("0", "2026-11-08T20:00:00Z", "A", "B")],
        date(2026, 11, 10): [],
    }
    published = datetime(2026, 11, 9, 6, 25, tzinfo=UTC)
    schedule = candidate_schedule(candidate, published, lambda day: slates.get(day, []))
    assert [row["event_id"] for row in schedule] == ["1"]


def transcript() -> dict:
    words = [
        {"text": word, "source_start_seconds": 10.0 + index, "source_end_seconds": 10.5 + index}
        for index, word in enumerate("I like Memphis plus three and a half here.".split())
    ]
    return {
        "source_start_seconds": 0.0,
        "source_end_seconds": 120.0,
        "segment_sha256": "b" * 64,
        "utterances": [
            {
                "utterance_index": 0,
                "speaker_label": "A",
                "source_start_seconds": 10.0,
                "source_end_seconds": 30.0,
                "text": "I like Memphis plus three and a half here.",
                "words": words,
            }
        ],
    }


def test_quote_evidence_requires_exact_substring_and_finds_word_times() -> None:
    utterances = {0: transcript()["utterances"][0]}
    segment = quote_evidence(utterances, 0, "Memphis plus three")
    assert segment["source_start_seconds"] == 12.0
    assert segment["source_end_seconds"] == 14.5
    assert quote_evidence(utterances, 0, "Memphis +3.5") is None
    assert quote_evidence(utterances, 7, "Memphis") is None


def test_build_payload_validates_and_drops_unusable_picks(tmp_path) -> None:
    candidate = classify(
        CHANNEL, entry("Monday NBA Picks - 11/9/26 l Craig Trapp & Indian Cowboy"), 2026
    )
    schedule = [game("401", "2026-11-10T00:30:00Z", "Memphis Grizzlies", "Toronto Raptors")]
    pick = {
        "picker_name": "Craig Trapp",
        "event_id": "401",
        "market_family": "game_side",
        "contract_type": "spread",
        "period": "game",
        "direction": "Memphis Grizzlies",
        "line": 3.5,
        "opinion_status": "active",
        "conviction_score": 3,
        "explicit_markers": ["like", "love"],
        "quotes": [{"utterance_index": 0, "exact_text": "I like Memphis plus three and a half here."}],
    }
    extraction = {
        "speakers": {"A": "Craig Trapp"},
        "picks": [
            pick,
            {**pick, "picker_name": "Someone Else"},
            {**pick, "event_id": "999"},
            {**pick, "direction": "Boston Celtics"},
            {**pick, "quotes": [{"utterance_index": 0, "exact_text": "made up"}]},
            {**pick, "market_family": "player_prop"},
        ],
    }
    published = datetime(2026, 11, 9, 6, 25, tzinfo=UTC)
    payload, dropped = build_payload(candidate, published, transcript(), schedule, extraction)
    assert len(dropped) == 5
    observations = payload["observations"]
    assert len(observations) == 1
    assert observations[0]["selection"] == "Memphis Grizzlies +3.5"
    assert observations[0]["source_seconds"] == 10.0
    assert observations[0]["conviction"]["explicit_markers"] == ["like"]
    assert payload["content"]["valid_from_date"] == "2026-11-09"
    validate_payload(payload, candidate.url)


def test_build_payload_returns_none_without_picks() -> None:
    candidate = classify(CHANNEL, entry("Monday NBA Picks - 11/9/26 l Craig Trapp"), 2026)
    payload, dropped = build_payload(
        candidate, datetime(2026, 11, 9, tzinfo=UTC), transcript(), [], {"picks": []}
    )
    assert payload is None and dropped == []


def test_parse_json_object_accepts_fenced_json() -> None:
    assert parse_json_object('```json\n{"picks": []}\n```') == {"picks": []}


def test_audio_cut_short_while_youtube_processes_is_refused() -> None:
    import pytest

    from nfl_audio_parser.nba_channel import check_complete

    check_complete(501.4, 502)
    check_complete(300.0, None)  # no reported length: nothing to compare
    with pytest.raises(RuntimeError, match="177 s of the video's 502 s"):
        check_complete(176.7, 502)


class _Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def read(self, *args) -> bytes:
        return self.body

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *args) -> None:
        return None


def test_espn_schedule_asks_the_mirror_host_when_the_api_host_refuses(monkeypatch) -> None:
    # Since 2026-12-02 ESPN's edge answers site.api.espn.com with 403 to this
    # server while site.web.api.espn.com serves the same scoreboard.
    import io
    import json
    import urllib.error

    from nfl_audio_parser import nba_channel

    board = {
        "events": [
            {
                "id": "401",
                "date": "2026-12-04T00:30Z",
                "competitions": [
                    {
                        "competitors": [
                            {"homeAway": "home", "team": {"displayName": "Boston Celtics"}},
                            {"homeAway": "away", "team": {"displayName": "Miami Heat"}},
                        ]
                    }
                ],
            }
        ]
    }
    asked: list[str] = []

    def urlopen(url: str, timeout: float = 0) -> _Response:
        asked.append(url)
        if "//site.api.espn.com/" in url:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b""))
        return _Response(json.dumps(board).encode())

    monkeypatch.setattr(nba_channel, "_espn_primary_refused", False, raising=False)
    monkeypatch.setattr(nba_channel.urllib.request, "urlopen", urlopen)
    events = nba_channel.espn_schedule(date(2026, 12, 3))
    assert [(row["away_team"], row["home_team"]) for row in events] == [
        ("Miami Heat", "Boston Celtics")
    ]
    assert asked == [
        "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261203",
        "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261203",
    ]
    # The rest of the run asks the mirror first.
    asked.clear()
    nba_channel.espn_schedule(date(2026, 12, 4))
    assert asked == [
        "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates=20261204"
    ]


def test_espn_schedule_raises_other_errors_without_the_mirror(monkeypatch) -> None:
    import io
    import urllib.error

    import pytest

    from nfl_audio_parser import nba_channel

    asked: list[str] = []

    def urlopen(url: str, timeout: float = 0) -> _Response:
        asked.append(url)
        raise urllib.error.HTTPError(url, 500, "Server Error", {}, io.BytesIO(b""))

    monkeypatch.setattr(nba_channel, "_espn_primary_refused", False, raising=False)
    monkeypatch.setattr(nba_channel.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.HTTPError):
        nba_channel.espn_schedule(date(2026, 12, 3))
    assert len(asked) == 1


BOT_CHECK = (
    "Unable to download YouTube audio: ERROR: [youtube] abc: Sign in to "
    "confirm you’re not a bot. Use --cookies for the authentication."
)


def _runner(tmp_path, sleeps: list[float]):
    from nfl_audio_parser import nba_channel

    return nba_channel.Runner(
        channel=nba_channel.CHANNELS["docs-sports"],
        state_path=tmp_path / "state.json",
        store_binary=tmp_path / "store",
        proxy="http://127.0.0.1:1",
        claude_binary="claude",
        claude_model="model",
        log=lambda line: None,
        sleep=sleeps.append,
    )


def test_download_waits_out_a_passing_youtube_bot_check(tmp_path, monkeypatch) -> None:
    from nfl_audio_parser import nba_channel

    answers = [RuntimeError(BOT_CHECK), RuntimeError(BOT_CHECK), "ok"]

    def download_audio(url, directory, proxy):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return (directory / "source.m4a", datetime(2026, 12, 5, tzinfo=UTC), 400.0)

    monkeypatch.setattr(nba_channel, "download_audio", download_audio)
    sleeps: list[float] = []
    path, _, _ = _runner(tmp_path, sleeps).download("https://example.test/v", tmp_path)

    assert path.name == "source.m4a"
    assert sleeps == list(nba_channel.BOT_CHECK_WAITS[:2])


def test_download_fails_other_errors_at_once_and_caps_bot_check_waits(
    tmp_path, monkeypatch
) -> None:
    import pytest

    from nfl_audio_parser import nba_channel

    def refused(url, directory, proxy):
        raise RuntimeError("Unable to download YouTube audio: HTTP Error 404")

    monkeypatch.setattr(nba_channel, "download_audio", refused)
    sleeps: list[float] = []
    runner = _runner(tmp_path, sleeps)
    with pytest.raises(RuntimeError, match="404"):
        runner.download("https://example.test/v", tmp_path)
    assert sleeps == []

    def blocked(url, directory, proxy):
        raise RuntimeError(BOT_CHECK)

    monkeypatch.setattr(nba_channel, "download_audio", blocked)
    for _ in range(3):  # a lasting block: later videos stop waiting
        with pytest.raises(RuntimeError, match="not a bot"):
            runner.download("https://example.test/v", tmp_path)
    assert sum(sleeps) <= nba_channel.BOT_CHECK_BUDGET
    assert sleeps[: len(nba_channel.BOT_CHECK_WAITS)] == list(nba_channel.BOT_CHECK_WAITS)


HUMAN_CHECK = (
    "Unable to download YouTube audio: ERROR: [youtube] abc: Sign in to "
    "confirm you're human. Use --cookies for the authentication."
)


def test_bot_check_covers_each_wording_of_youtubes_sign_in_refusal() -> None:
    from nfl_audio_parser import nba_channel

    assert nba_channel.is_bot_check(BOT_CHECK)
    assert nba_channel.is_bot_check(HUMAN_CHECK)
    assert nba_channel.is_bot_check(HUMAN_CHECK.replace("'", "’"))
    # Age-gated and members-only videos are the video's own limits.
    assert not nba_channel.is_bot_check(
        "ERROR: [youtube] abc: Sign in to confirm your age. This video may be "
        "inappropriate for some users."
    )
    assert not nba_channel.is_bot_check("ERROR: [youtube] abc: Join this channel")


def test_download_waits_out_the_human_wording_of_the_bot_check(
    tmp_path, monkeypatch
) -> None:
    from nfl_audio_parser import nba_channel

    answers = [RuntimeError(HUMAN_CHECK), "ok"]

    def download_audio(url, directory, proxy):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return (directory / "source.m4a", datetime(2026, 12, 5, tzinfo=UTC), 400.0)

    monkeypatch.setattr(nba_channel, "download_audio", download_audio)
    sleeps: list[float] = []
    path, _, _ = _runner(tmp_path, sleeps).download("https://example.test/v", tmp_path)

    assert path.name == "source.m4a"
    assert sleeps == [nba_channel.BOT_CHECK_WAITS[0]]


def test_a_bot_check_failure_does_not_use_up_the_videos_attempts(
    tmp_path, monkeypatch
) -> None:
    from nfl_audio_parser import nba_channel

    def blocked(url, directory, proxy):
        raise RuntimeError(HUMAN_CHECK)

    def refused(url, directory, proxy):
        raise RuntimeError("Unable to download YouTube audio: HTTP Error 404")

    candidate = nba_channel.Candidate(
        url="https://example.test/v",
        reference_hash="h",
        title="t",
        title_date=date(2026, 12, 11),
        pickers=("a",),
        program_name="p",
    )
    runner = _runner(tmp_path, [])
    runner.bot_check_wait_left = 0  # a lasting block: fail without waiting

    monkeypatch.setattr(nba_channel, "download_audio", blocked)
    for _ in range(nba_channel.MAX_ATTEMPTS):
        assert runner.process(candidate)["status"] == "failed"
    assert runner.state["h"]["attempts"] == 0

    monkeypatch.setattr(nba_channel, "download_audio", refused)
    runner.process(candidate)
    assert runner.state["h"]["attempts"] == 1


def test_a_lasting_block_is_deferred_while_a_later_run_can_still_get_the_show(
    tmp_path, monkeypatch
) -> None:
    from nfl_audio_parser import nba_channel

    def blocked(url, directory, proxy):
        raise RuntimeError(BOT_CHECK)

    def broken(url, directory, proxy):
        raise RuntimeError("Unable to download YouTube audio: HTTP Error 404")

    def candidate(day: date):
        return nba_channel.Candidate(
            url="https://example.test/v",
            reference_hash=day.isoformat(),
            title="t",
            title_date=day,
            pickers=("a",),
            program_name="p",
        )

    def status_at(hour: int, minute: int, slate: date) -> str:
        runner = _runner(tmp_path, [])
        runner.bot_check_wait_left = 0  # the block outlasted the run's waits
        runner.now = lambda: datetime(
            2026, 12, 28, hour, minute, tzinfo=nba_channel.EASTERN
        )
        return runner.process(candidate(slate))["status"]

    show_day = date(2026, 12, 28)
    monkeypatch.setattr(nba_channel, "download_audio", blocked)
    # the 2 and 8 AM runs: later runs can still bring today's show in
    assert status_at(2, 35, show_day) == "deferred"
    assert status_at(8, 35, show_day) == "deferred"
    # a show posted mid-morning is first tried at noon; the 4 and 7 PM runs
    # can still bring it in, so a block on the noon or 4 PM run waits too
    assert status_at(12, 35, show_day) == "deferred"
    assert status_at(16, 35, show_day) == "deferred"
    # tomorrow's show, blocked tonight: tomorrow's runs still come first
    assert status_at(19, 35, date(2026, 12, 29)) == "deferred"
    # the show day's last run, or an older slate: no run left that can help
    assert status_at(19, 35, show_day) == "failed"
    assert status_at(2, 35, date(2026, 12, 27)) == "failed"
    # a deferred video stays pending without spending an attempt
    runner = _runner(tmp_path, [])
    assert runner.state[show_day.isoformat()]["attempts"] == 0
    # any other error fails the run at once, whatever the hour
    monkeypatch.setattr(nba_channel, "download_audio", broken)
    assert status_at(2, 35, show_day) == "failed"

    # a deferred video leaves the run green; a failed one still fails it
    monkeypatch.setenv("NBA_CHANNEL_LOCK", str(tmp_path / "lock"))
    monkeypatch.setattr(nba_channel, "export_picks", lambda *args: {})
    for status, code in (("deferred", 0), ("failed", 1)):
        monkeypatch.setattr(
            nba_channel.Runner, "run", lambda self, *args, s=status: [{"status": s}]
        )
        assert nba_channel.main(["--state", str(tmp_path / "s.json"), "run"]) == code


def test_the_defer_hour_is_the_timers_last_run_of_the_day() -> None:
    """A lasting block fails the run only on the slate day's last timer run,
    so the defer hour follows the timer's schedule."""
    import re
    from pathlib import Path

    from nfl_audio_parser import nba_channel

    timer = (
        Path(__file__).resolve().parents[2]
        / "decision-helper-bot/deploy/nba-channel-intake.timer"
    ).read_text(encoding="utf-8")
    hours = re.search(r"^OnCalendar=\S+ ([\d,]+):00:00", timer, re.MULTILINE)
    assert hours, "timer OnCalendar not found"
    assert nba_channel.BLOCK_DEFER_UNTIL_HOUR == max(
        int(hour) for hour in hours.group(1).split(",")
    )


MEDIA_REFUSED = (
    "Unable to download YouTube audio: ERROR: unable to download video data: "
    "HTTP Error 403: Forbidden"
)


def test_a_refused_audio_stream_is_waited_out_like_the_bot_check(
    tmp_path, monkeypatch
) -> None:
    from nfl_audio_parser import nba_channel

    # As a bot check lifts, YouTube can hand out the video's stream address
    # and still refuse the stream itself (HTTP 403) for a while.
    answers = [RuntimeError(BOT_CHECK), RuntimeError(MEDIA_REFUSED), "ok"]

    def download_audio(url, directory, proxy):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return (directory / "source.m4a", datetime(2026, 12, 5, tzinfo=UTC), 400.0)

    monkeypatch.setattr(nba_channel, "download_audio", download_audio)
    sleeps: list[float] = []
    path, _, _ = _runner(tmp_path, sleeps).download("https://example.test/v", tmp_path)

    assert path.name == "source.m4a"
    assert sleeps == list(nba_channel.BOT_CHECK_WAITS[:2])


def test_a_refused_audio_stream_does_not_use_up_the_videos_attempts(
    tmp_path, monkeypatch
) -> None:
    from nfl_audio_parser import nba_channel

    def refused(url, directory, proxy):
        raise RuntimeError(MEDIA_REFUSED)

    candidate = nba_channel.Candidate(
        url="https://example.test/v",
        reference_hash="h",
        title="t",
        title_date=date(2026, 12, 19),
        pickers=("a",),
        program_name="p",
    )
    runner = _runner(tmp_path, [])
    runner.bot_check_wait_left = 0  # a lasting refusal: fail without waiting

    monkeypatch.setattr(nba_channel, "download_audio", refused)
    for _ in range(nba_channel.MAX_ATTEMPTS):
        assert runner.process(candidate)["status"] == "failed"
    assert runner.state["h"]["attempts"] == 0


def test_only_youtubes_refusal_of_the_stream_counts_as_a_passing_block() -> None:
    from nfl_audio_parser import nba_channel

    assert nba_channel.is_passing_block(MEDIA_REFUSED)
    assert nba_channel.is_passing_block(BOT_CHECK)
    assert nba_channel.is_passing_block(HUMAN_CHECK)
    # A missing video, a 403 from another service, and the age gate are not.
    assert not nba_channel.is_passing_block(
        "Unable to download YouTube audio: ERROR: unable to download video data: "
        "HTTP Error 404: Not Found"
    )
    assert not nba_channel.is_passing_block("AssemblyAI HTTP Error 403: Forbidden")
    assert not nba_channel.is_passing_block(
        "ERROR: [youtube] abc: Sign in to confirm your age."
    )


def test_download_audio_retries_a_stalled_audio_stream(tmp_path, monkeypatch) -> None:
    """yt-dlp called from Python retries no download unless told to, so one
    stalled read on the stream used to fail the video (2026-12-23). A real
    yt-dlp download from a local server whose first stream request stalls."""
    import http.server
    import threading
    import time

    from nfl_audio_parser import nba_channel

    body = b"\x00" * 4096
    asks: list[str] = []
    stalled = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_GET(self) -> None:
            asks.append(self.headers.get("Range") or "")
            # The first ask is yt-dlp looking at the link; stall the next one,
            # the download itself, past the socket timeout.
            if len(asks) == 2:
                stalled.wait(5)
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Last-Modified", "Wed, 23 Dec 2026 12:00:00 GMT")
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(nba_channel, "SOCKET_TIMEOUT", 0.5)
    try:
        audio, published, _ = nba_channel.download_audio(
            f"http://127.0.0.1:{server.server_address[1]}/show.m4a", tmp_path, None
        )
    finally:
        stalled.set()
        server.shutdown()
        server.server_close()
    assert audio.read_bytes() == body
    assert published == datetime(2026, 12, 23, 12, tzinfo=UTC)
    assert len(asks) >= 3

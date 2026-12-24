"""Runs the real deploy/install-live-bet-tester under LIVE_BET_TEST_ROOT."""
import io
import os
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from live_bet.store import Store

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "install-live-bet-tester"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="bash installer")


def archive(tmp_path, *, rows=1, extra=None):
    """A tar.gz like the laptop sends: an sqlite3 .backup copy and the cache."""
    src = tmp_path / f"src-{rows}"
    src.mkdir()
    store = Store(src / "live.sqlite3")
    for n in range(rows):
        store.set_group(3, 7, -20 - n, enabled=True)
    if rows > 1:
        store.authorize_linked_group(3, 7, -20, -98)
    backup = sqlite3.connect(src / "live-bet.sqlite3")
    store.db.backup(backup)
    backup.close()
    store.db.close()
    (src / "first-half-cache").mkdir()
    (src / "first-half-cache" / "nba-1-half.json").write_text("{}")
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        tar.add(src / "live-bet.sqlite3", "live-bet.sqlite3")
        tar.add(src / "first-half-cache", "first-half-cache")
        if extra:
            extra(tar)
    return out.getvalue()


def stand_in_systemctl(folder, active):
    """Never the host's systemctl: once the real bot runs, is-active would say so."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "systemctl").write_text(
        '#!/bin/sh\n[ "$*" = "show live-bet-tester.service --property=ActiveState --value" ] || exit 1\n'
        + ("echo active\n" if active else "echo inactive\n"))
    (folder / "systemctl").chmod(0o755)
    return folder


def run(root, *args, stdin=b"", env=None, active=False):
    stand_in = stand_in_systemctl(root.parent / f"systemctl-{'active' if active else 'inactive'}", active)
    return subprocess.run(
        ["bash", str(SCRIPT), *args], input=stdin, capture_output=True, timeout=60,
        env={**os.environ, "PATH": f"{stand_in}:{os.environ['PATH']}", "LIVE_BET_TEST_ROOT": str(root),
             "LIVE_BET_PYTHON": sys.executable, **(env or {})},
    )


def state(root):
    return root / "var/lib/live-bet-tester"


def test_import_state_installs_archive_then_moves_old_state_aside(tmp_path):
    root = tmp_path / "AK's staging"
    first = run(root, "--import-state", stdin=archive(tmp_path, rows=1))
    assert first.returncode == 0, first.stderr.decode()
    out = first.stdout.decode()
    assert "practice_groups: 1" in out and "linked_group_exception: 0" in out
    assert "picker_poll_target: 0" in out and "first-half-cache files: 1" in out
    db = state(root) / "live-bet.sqlite3"
    assert sqlite3.connect(db).execute("SELECT count(*) FROM practice_groups").fetchone() == (1,)
    assert (state(root) / "first-half-cache" / "nba-1-half.json").read_text() == "{}"

    second = run(root, "--import-state", stdin=archive(tmp_path, rows=2))
    assert second.returncode == 0, second.stderr.decode()
    assert b"linked_group_exception: 1" in second.stdout
    assert sqlite3.connect(db).execute("SELECT count(*) FROM practice_groups").fetchone() == (2,)
    names = sorted(p.name for p in state(root).iterdir())
    assert len([n for n in names if n.startswith("live-bet.sqlite3.before-import-")]) == 1
    assert len([n for n in names if n.startswith("first-half-cache.before-import-")]) == 1
    assert not [n for n in names if n.startswith(".import")]
    old = next(state(root).glob("live-bet.sqlite3.before-import-*"))
    with sqlite3.connect(old) as saved:
        assert saved.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert saved.execute("SELECT count(*) FROM practice_groups").fetchone() == (1,)
    assert next(state(root).glob("first-half-cache.before-import-*/nba-1-half.json")).read_text() == "{}"
    third = run(root, "--import-state", stdin=archive(tmp_path, rows=3))
    assert third.returncode == 0, third.stderr.decode()
    backups = list(state(root).glob("live-bet.sqlite3.before-import-*"))
    assert sorted(sqlite3.connect(p).execute("SELECT count(*) FROM practice_groups").fetchone()[0]
                  for p in backups) == [1, 2]


def test_import_state_refuses_unexpected_entries_and_changes_nothing(tmp_path):
    root = tmp_path / "operator's staging"
    assert run(root, "--import-state", stdin=archive(tmp_path)).returncode == 0
    before = sorted(p.name for p in state(root).iterdir())

    def symlink(tar):
        link = tarfile.TarInfo("first-half-cache/another.json")
        link.type, link.linkname = tarfile.SYMTYPE, "nba-1-half.json"
        tar.addfile(link)

    bad = run(root, "--import-state", stdin=archive(tmp_path, rows=2, extra=symlink))
    assert bad.returncode != 0 and b"Unexpected entry" in bad.stderr
    assert sorted(p.name for p in state(root).iterdir()) == before
    garbage = run(root, "--import-state", stdin=b"not a tar.gz")
    assert garbage.returncode != 0
    assert sorted(p.name for p in state(root).iterdir()) == before


def test_import_state_refuses_while_the_bot_runs(tmp_path):
    root = tmp_path / "root"
    assert run(root, "--import-state", stdin=archive(tmp_path)).returncode == 0
    before = sorted(p.name for p in state(root).iterdir())
    busy = run(root, "--import-state", stdin=archive(tmp_path, rows=2), active=True)
    assert busy.returncode == 1 and b"The bot is running" in busy.stderr
    assert sorted(p.name for p in state(root).iterdir()) == before
    db = state(root) / "live-bet.sqlite3"
    assert sqlite3.connect(db).execute("SELECT count(*) FROM practice_groups").fetchone() == (1,)


INVOCATION = "a" * 32


def fake_host(tmp_path, journal):
    """systemctl/journalctl stand-ins, and a Python whose -c getMe check answers offline."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "systemctl.log"
    (bin_dir / "systemctl").write_text(
        '#!/bin/bash\n'
        f'echo "$*" >> "{calls}"\n'
        'case "$*" in\n'
        '  *ActiveState*) echo inactive ;;\n'
        f'  *InvocationID*) echo {INVOCATION} ;;\n'
        'esac\n')
    (bin_dir / "journalctl").write_text(
        '#!/bin/bash\n'
        f'case " $* " in *" _SYSTEMD_INVOCATION_ID={INVOCATION} "*) ;; '
        '*) echo "Conflict from PRIOR invocation";; esac\n'
        f'cat "{journal}"\n'
        'exit "${JOURNAL_STATUS:-0}"\n')
    (bin_dir / "python").write_text(
        f'#!/bin/bash\nif [[ "$1" == -c ]]; then cat >/dev/null; echo live_bet_tester_bot; exit 0; fi\n'
        f'exec {sys.executable} "$@"\n')
    for name in ("systemctl", "journalctl", "python"):
        (bin_dir / name).chmod(0o755)
    return bin_dir, calls


@pytest.mark.parametrize(("conflict", "journal_status"), [(True, 0), (False, 0), (False, 1)])
def test_start_backs_out_when_conflict_or_journal_unreadable(tmp_path, conflict, journal_status):
    root = tmp_path / "root"
    assert run(root, "--import-state", stdin=archive(tmp_path)).returncode == 0
    cfg = root / "etc/live-bet-tester"
    cfg.mkdir(parents=True)
    (cfg / "env").write_text("LIVE_BET_BOT_TOKEN=1:x\nLIVE_BET_BOT_USERNAME=live_bet_tester_bot\n"
                             "LIVE_BET_USER_ID=7\n")
    exe = root / "opt/live-bet-tester/current/.venv/bin/live-bet-tester"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    journal = tmp_path / "journal.txt"
    # A long log with the conflict early: grep -q stops reading before the end.
    lines = ["telegram.error.Conflict: terminated by other getUpdates request"] if conflict else []
    journal.write_text("\n".join(lines + [f"line {n}" for n in range(200000)]) + "\n")
    bin_dir, calls = fake_host(tmp_path, journal)
    result = run(root, "--start", env={"PATH": f"{bin_dir}:{os.environ['PATH']}",
                                       "LIVE_BET_PYTHON": str(bin_dir / "python"), "LIVE_BET_START_WAIT": "0",
                                       "JOURNAL_STATUS": str(journal_status)})
    sent = calls.read_text().splitlines()
    assert "enable --now live-bet-tester.service" in sent
    if conflict or journal_status:
        reason = b"another copy" if conflict else b"Cannot read the startup journal"
        assert result.returncode == 1 and reason in result.stderr
        assert "disable --now live-bet-tester.service" in sent
    else:
        assert result.returncode == 0, result.stderr.decode()
        assert not any(c.startswith("disable") for c in sent)


def test_start_refuses_without_configuration(tmp_path):
    result = run(tmp_path / "root", "--start")
    assert result.returncode == 1 and b"run --configure first" in result.stderr

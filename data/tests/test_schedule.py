"""Cadence guard: collect only while the NYSE regular session is open.

Prediction markets trade overnight and at weekends, but the dataset exists to
align a book against an option chain and options are not quoted then, so an
off-hours book row has nothing to compare with. `schedule.collect_offhours`
turns the old hourly off-hours sampling back on.
"""
import datetime as dt
import plistlib
import shutil
import subprocess
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import config
from util import UTC, should_run_daily, should_run_snapshot

ET = ZoneInfo("America/New_York")


@pytest.mark.parametrize("when_et,expected", [
    # Regular session: every 15-minute tick runs.
    (dt.datetime(2026, 9, 16, 9, 30, tzinfo=ET), True),
    (dt.datetime(2026, 9, 16, 9, 45, tzinfo=ET), True),
    (dt.datetime(2026, 9, 16, 10, 15, tzinfo=ET), True),
    (dt.datetime(2026, 9, 16, 15, 45, tzinfo=ET), True),
    # The close itself is in session; a minute later is not.
    (dt.datetime(2026, 9, 16, 16, 0, tzinfo=ET), True),
    (dt.datetime(2026, 9, 16, 16, 15, tzinfo=ET), False),
    # Outside the session nothing runs, not even on the hour.
    (dt.datetime(2026, 9, 16, 20, 0, tzinfo=ET), False),
    (dt.datetime(2026, 9, 16, 20, 30, tzinfo=ET), False),
    (dt.datetime(2026, 9, 16, 4, 0, tzinfo=ET), False),
    (dt.datetime(2026, 9, 16, 8, 0, tzinfo=ET), False),
])
def test_cadence(when_et, expected):
    assert should_run_snapshot(when_et.astimezone(UTC))[0] is expected


def test_weekend_is_silent():
    """Saturday: the venues are open, the NYSE is not, so we do not collect."""
    sat = dt.datetime(2026, 9, 19, 13, 0, tzinfo=ET)
    assert should_run_snapshot(sat.astimezone(UTC))[0] is False


def test_holiday_is_silent():
    xmas = dt.datetime(2026, 12, 25, 12, 0, tzinfo=ET)
    assert should_run_snapshot(xmas.astimezone(UTC))[0] is False


def test_after_dst_change_session_ticks_still_run():
    """16 Nov 2026 is EST; 10:15 local must still be an in-session tick."""
    when = dt.datetime(2026, 11, 16, 10, 15, tzinfo=ET)
    assert should_run_snapshot(when.astimezone(UTC))[0] is True


def test_offhours_flag_restores_hourly_sampling(monkeypatch):
    """The old behaviour is one config flag away, and still hourly not 15-min."""
    cfg = config.markets_cfg()
    patched = {**cfg, "schedule": {**cfg["schedule"], "collect_offhours": True}}
    monkeypatch.setattr(config, "markets_cfg", lambda: patched)
    import util
    monkeypatch.setattr(util, "markets_cfg", lambda: patched)
    evening = dt.datetime(2026, 9, 16, 20, 0, tzinfo=ET)
    assert should_run_snapshot(evening.astimezone(UTC))[0] is True
    assert should_run_snapshot(evening.replace(minute=30).astimezone(UTC))[0] is False


def _et(day, hour, minute, month=9):
    return dt.datetime(2026, month, day, hour, minute, tzinfo=ET)


FRIDAY, MONDAY = _et(18, 17, 30), _et(21, 17, 30)


@pytest.mark.parametrize("now,last,expected", [
    (MONDAY, FRIDAY, True),
    (MONDAY - dt.timedelta(minutes=1), FRIDAY, False),        # Monday's close is not in yet
    (MONDAY + dt.timedelta(hours=1), MONDAY, False),          # done: the next hourly tick
    (_et(19, 12, 30), FRIDAY, False),                         # the weekend has nothing new
    (_et(19, 0, 30), _et(17, 17, 30), True),                  # Friday missed, caught up at night
    (_et(21, 9, 30), _et(17, 17, 30), False),                 # missed, but the session is open
    (_et(21, 16, 30), _et(17, 17, 30), True),                 # ... so after its close
    (_et(25, 18, 30, month=12), _et(24, 17, 30, month=12), False),            # Christmas
    (_et(27, 14, 30, month=11), _et(25, 17, 30, month=11), False),            # half day, 17:30 still
    (MONDAY, None, True),
])
def test_the_daily_job_runs_once_a_session_after_the_close(now, last, expected):
    for zone in ("Asia/Singapore", "Europe/Warsaw"):          # wherever the laptop is
        assert should_run_daily(last, now.astimezone(ZoneInfo(zone)))[0] is expected


def test_the_daily_job_is_not_tied_to_an_hour_of_local_time():
    """launchd keeps the zone the machine booted in, so a local hour moves with travel."""
    folder = Path(__file__).resolve().parents[2] / "scheduling"
    settings = plistlib.loads((folder / "com.polyoptions.daily.plist").read_bytes())
    assert set(settings["StartCalendarInterval"]) == {"Minute"}


@pytest.mark.parametrize("job", ["snapshot", "recordbets"])
def test_the_jobs_behind_the_bets_do_not_run_in_the_background(job):
    """A bet is dropped when its second read comes 2 minutes after the first,
    and a background recorder needs most of that to price the cycle."""
    folder = Path(__file__).resolve().parents[2] / "scheduling"
    settings = plistlib.loads((folder / f"com.polyoptions.{job}.plist").read_bytes())
    assert settings["ProcessType"] == "Standard" and not settings.get("LowPriorityIO")


@pytest.mark.parametrize("refusals,code", [(0, 0), (5, 0), (1000, 1)])
def test_the_installer_waits_for_launchd_and_never_calls_a_refused_job_installed(tmp_path, refusals,
                                                                                 code):
    """launchd refuses a job whose old process is still ending. The installer
    used to say "installed" then, and the job was gone."""
    repo, tools, calls = tmp_path / "repo", tmp_path / "tools", tmp_path / "calls"
    shutil.copytree(Path(__file__).resolve().parents[2] / "scheduling", repo / "scheduling")
    launchctl = (f'echo "$1" >> "{calls}"\n[ "$1" = bootstrap ] || exit 0\n'
                 f'[ "$(grep -c bootstrap "{calls}")" -gt {refusals} ] && echo loaded >> "{calls}"')
    for path, body in ((repo / ".venv/bin/python", "exit 0"), (tools / "plutil", "exit 0"),
                       (tools / "sleep", "exit 0"), (tools / "launchctl", launchctl)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)
    done = subprocess.run([repo / "scheduling" / "install.sh"], capture_output=True, text=True,
                          env={"HOME": str(tmp_path), "PATH": f"{tools}:/usr/bin:/bin"})
    assert done.returncode == code
    assert (done.stdout.count("installed com.polyoptions.") == calls.read_text().count("loaded")
            == (0 if code else 4))
    assert ("NOT running" in done.stderr) is bool(code)

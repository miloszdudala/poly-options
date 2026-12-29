"""Guard results must be unpacked, and a snapshot must respect its deadline.

`should_run_kalshi()` returns (bool, reason). `if should_run_kalshi():` tests the
truthiness of a 2-tuple, which is always True - so Kalshi ran on every tick for
as long as that call site existed, silently ignoring interval_minutes. It cost
~140 s and ~3x the rows on three ticks in four, and nothing failed loudly.
"""
import datetime as dt
import time
from pathlib import Path

import pytest

import jobs
import kalshi
import poly_books
import util


@pytest.fixture
def stub(monkeypatch):
    """Neutralise every network phase; record which ones ran."""
    ran = {"books": 0, "kalshi": 0, "options": 0, "tables": [], "slept": [], "order": [],
           "levels": 3}
    monkeypatch.setattr(jobs, "_markets_for_books", lambda run: [])
    import poly_discover
    import poly_events
    monkeypatch.setattr(poly_discover, "discover", lambda *a, **k: ([], True))
    monkeypatch.setattr(poly_discover, "tracked_markets", lambda *a, **k: [])
    monkeypatch.setattr(poly_events, "refresh_events", lambda *a, **k: {})
    monkeypatch.setattr(jobs, "write_meta", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "read_meta", lambda *a, **k: None)

    def books(*a, table="poly_books", **k):
        ran["books"] += 1
        ran["tables"].append(table)
        ran["order"].append(table)
        return {"levels": ran["levels"]}, {}
    monkeypatch.setattr(poly_books, "collect_books", books)
    monkeypatch.setattr(jobs, "_pause", lambda s: ran["slept"].append(s))
    monkeypatch.setattr(kalshi, "collect",
                        lambda *a, **k: (ran.__setitem__("kalshi", ran["kalshi"] + 1), {})[1])
    import options
    monkeypatch.setattr(options, "collect_options",
                        lambda *a, **k: (ran.__setitem__("options", ran["options"] + 1),
                                         ran["order"].append("options"), {})[2])
    monkeypatch.setattr(jobs, "is_regular_hours", lambda *a, **k: True)
    monkeypatch.setattr(jobs, "_record_bets",
                        lambda cycle_id: ran["order"].append(f"bets {cycle_id}"))
    import live
    monkeypatch.setattr(live, "collect_live", lambda *a, **k: (ran["order"].append("live"), {})[1])
    return ran


def test_kalshi_guard_is_unpacked_not_truthiness_tested(stub, monkeypatch):
    monkeypatch.setattr(jobs, "should_run_kalshi", lambda *a: (False, "not a boundary"))
    run = jobs.Run("snapshot")
    jobs.job_snapshot(run)
    assert stub["kalshi"] == 0, "a (False, reason) tuple must not run Kalshi"
    assert stub["books"] == 2 and stub["options"] == 1   # first read + recheck


def test_kalshi_runs_when_the_guard_says_so(stub, monkeypatch):
    monkeypatch.setattr(jobs, "should_run_kalshi", lambda *a: (True, "every tick"))
    jobs.job_snapshot(jobs.Run("snapshot"))
    assert stub["kalshi"] == 1


def test_deadline_abandons_later_phases(stub, monkeypatch):
    """A blown budget must cost the rest of THIS run, not the next tick."""
    monkeypatch.setattr(jobs, "should_run_kalshi", lambda *a: (True, "every tick"))
    run = jobs.Run("snapshot", deadline_seconds=0.001)
    time.sleep(0.01)
    jobs.job_snapshot(run)
    assert run.status == "truncated"
    assert stub["books"] == 1, "work already done is still written"
    assert stub["kalshi"] == 0 and stub["options"] == 0


def test_no_deadline_means_no_truncation(stub, monkeypatch):
    monkeypatch.setattr(jobs, "should_run_kalshi", lambda *a: (True, "every tick"))
    run = jobs.Run("snapshot")
    assert run.out_of_time() is False
    jobs.job_snapshot(run)
    assert run.status == "ok"


def test_books_are_read_twice_the_second_time_into_the_recheck_table(stub, monkeypatch):
    monkeypatch.setattr(jobs, "should_run_kalshi", lambda *a: (False, "not a boundary"))
    jobs.job_snapshot(jobs.Run("snapshot"))
    assert stub["tables"] == ["poly_books", "poly_books_recheck"]
    # The stubbed phases take no time, so the job waits out the full delay.
    assert stub["slept"] and 29 < stub["slept"][0] <= 30


def test_recheck_can_be_switched_off(stub, monkeypatch):
    monkeypatch.setattr(jobs, "should_run_kalshi", lambda *a: (False, "not a boundary"))
    cfg = jobs.markets_cfg()
    monkeypatch.setitem(cfg["schedule"], "recheck_books_after_seconds", 0)
    monkeypatch.setattr(jobs, "markets_cfg", lambda: cfg)
    jobs.job_snapshot(jobs.Run("snapshot"))
    assert stub["tables"] == ["poly_books"]


def test_http_stops_retrying_past_the_deadline():
    """The retry ladder is what turned a blip into a 26-minute run."""
    http = util.Http(deadline=util.steady_seconds() - 1)
    assert http.past_deadline() is True
    got = http.get("https://clob.polymarket.com/book", venue="polymarket", identifier="x")
    assert got is None
    assert http.failures and "deadline" in http.failures[0]["error"]


def test_bets_are_recorded_right_after_the_books_from_options_read_before_them(stub):
    run = jobs.Run("snapshot")
    jobs.job_snapshot(run)
    assert stub["order"] == ["options", "live", "poly_books", f"bets {run.cycle_id}",
                             "poly_books_recheck"]


def test_the_recorder_is_started_on_the_cycle_it_belongs_to(monkeypatch, tmp_path):
    started = {}
    monkeypatch.setattr(jobs.subprocess, "Popen", lambda args, **k: started.update(k, args=args))
    repo, _ = jobs.REPO, (tmp_path / "data" / "logs").mkdir(parents=True)
    monkeypatch.setattr(jobs, "REPO", tmp_path)
    jobs._record_bets("c1")
    python, script, *rest = started["args"]
    assert (repo / Path(script).relative_to(tmp_path)).is_file()
    assert rest == ["--cycle", "c1"] and started["cwd"] == tmp_path
    assert started["start_new_session"]                        # it outlives the collector


@pytest.mark.parametrize("in_hours,levels", [(False, 3), (True, 0)])
def test_no_bets_are_recorded_out_of_hours_or_without_books(stub, monkeypatch, in_hours, levels):
    monkeypatch.setattr(jobs, "is_regular_hours", lambda *a, **k: in_hours)
    stub["levels"] = levels
    jobs.job_snapshot(jobs.Run("snapshot"))
    assert not [step for step in stub["order"] if step.startswith("bets")]


@pytest.mark.parametrize("crash,code", [(False, 0), (True, 1)])
def test_the_daily_job_runs_once_and_then_waits_for_the_next_session(monkeypatch, crash, code):
    """Fired every hour, it runs once: a second tick finds the stamp of the
    first, also after a crash. A run cut short leaves none and is repeated."""
    meta, ran = {}, []

    def daily(run):
        run.started -= dt.timedelta(hours=1)                   # as if it took an hour
        ran.append(run)
        if crash:
            raise RuntimeError("source down")

    monkeypatch.setattr(jobs, "ensure_dirs", lambda: None)
    monkeypatch.setattr(jobs, "write_run_summary", lambda row: None)
    monkeypatch.setattr(jobs, "write_failures", lambda *a: None)
    monkeypatch.setattr(jobs, "read_meta", meta.get)
    monkeypatch.setattr(jobs, "write_meta", meta.__setitem__)
    monkeypatch.setitem(jobs.JOBS, "daily", daily)
    monkeypatch.setattr(jobs, "should_run_daily",
                        lambda last: (last is None, ""))
    assert jobs.main(["daily"]) == code
    assert jobs.main(["daily"]) == 0 and len(ran) == 1
    # The start, not the end: a late catch-up may end after the next one is due.
    assert meta["last_daily"] == {"at_utc": util.utc_iso(ran[0].started),
                                  "cycle_id": ran[0].cycle_id}
    assert jobs.main(["daily", "--force"]) == code and len(ran) == 2

    def killed(run):
        raise KeyboardInterrupt
    meta.clear()
    monkeypatch.setitem(jobs.JOBS, "daily", killed)
    with pytest.raises(KeyboardInterrupt):
        jobs.main(["daily"])
    assert "last_daily" not in meta

"""proof/: rows are only added, on main, whatever is checked out."""
from __future__ import annotations

import subprocess

import pandas as pd
import pytest

import record_bets as rb
import replay

HEADER = "# Bets\n\n| Written | Book | Deadline | Market ID | Market |\n|---|---|---|---|---|\n"


def _position():
    when = pd.Timestamp("2026-11-06T15:00:00Z")
    p = replay.Position(market_id="m1", side="NO", ticker="META", contract_type="hit_up",
                        level=640.0, deadline=when, period="weekly", direction="down", vol="calm",
                        entry_cycle_id="c", entry_at=when, win_prob=0.9, shares=10.0,
                        cost_usd=8.0, ev_usd=1.0)
    p.fills.append(replay.Fill("c", when, 0, 0.8, 10.0, 0.0, 8.0, 1.0, 20.0))
    return p


def test_a_written_row_gives_back_its_market_id():
    row = rb.table_row(_position(), pd.Timestamp("2026-11-06T15:05:00Z"), "abc", "Hit $640?")
    assert rb.market_ids(HEADER + row) == {"m1"}
    assert "2026-11-06 15:05:00" in row and "| NO |" in row and "| 90.0% |" in row


def test_a_pipe_in_a_question_cannot_shift_the_columns():
    row = rb.table_row(_position(), pd.Timestamp("2026-11-06T15:05:00Z"), "abc", "a | b")
    assert rb.market_ids(row) == {"m1"}


def test_the_header_is_not_read_as_a_market():
    assert rb.market_ids(HEADER) == set()


@pytest.fixture
def repo(tmp_path):
    def run(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    (tmp_path / rb.BETS).parent.mkdir(parents=True)
    (tmp_path / rb.BETS).write_text(HEADER)
    run("add", rb.BETS)
    run("commit", "-q", "-m", "start")
    return tmp_path


def test_appending_on_main_from_main_keeps_the_checkout_clean(repo):
    rb.append_to_main(repo, "| 2026 | row |\n", "one")
    assert (repo / rb.BETS).read_text() == HEADER + "| 2026 | row |\n"
    assert rb.git(repo, "status", "--porcelain") == ""


def test_appending_leaves_another_branch_and_its_staged_work_alone(repo):
    rb.git(repo, "checkout", "-q", "-b", "work")
    (repo / "other.txt").write_text("staged")
    rb.git(repo, "add", "other.txt")
    rb.append_to_main(repo, "| 2026 | row |\n", "one")
    rb.append_to_main(repo, "| 2026 | two |\n", "two")
    assert rb.read_main(repo) == HEADER + "| 2026 | row |\n| 2026 | two |\n"
    assert (repo / rb.BETS).read_text() == HEADER
    assert rb.git(repo, "branch", "--show-current") == "work"
    assert rb.git(repo, "diff", "--cached", "--name-only") == "other.txt"


def test_a_ticker_with_stale_bars_is_behind():
    stamp = pd.Timestamp("2026-11-06T15:00:00Z")
    today = pd.DataFrame({"symbol": ["META", "AAPL"],
                          "bar_time": [stamp - pd.Timedelta(minutes=5),
                                       stamp - pd.Timedelta(minutes=30)]})
    assert rb.tickers_behind(today, ["META", "AAPL", "MSFT"], stamp) == ["AAPL", "MSFT"]


def test_fresh_bars_win_an_overlap_with_the_store():
    when = pd.Timestamp("2026-11-06T15:00:00Z")
    stored = pd.DataFrame({"symbol": ["META"], "bar_time": [when], "open": [1.0]})
    fresh = pd.DataFrame({"symbol": ["META"], "bar_time": [when], "open": [2.0]})
    assert rb.bars_with_recent(stored, fresh)["open"].tolist() == [2.0]


def test_a_touch_of_the_day_before_is_seen_without_that_days_bars_in_the_store(monkeypatch):
    """Monday's bars reach the store with Monday evening's daily job. The laptop
    slept through it, and on Tuesday the barrier Monday printed looked untouched."""
    import store
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    opens = pd.to_datetime(["2026-12-21 10:00", "2026-12-22 10:00"]).tz_localize(ZoneInfo("America/New_York"))
    week = pd.DataFrame({"Open": 100.0, "High": [111.0, 101.0], "Low": 99.0, "Close": 100.0}, index=opens)
    yahoo = SimpleNamespace(Ticker=lambda s: SimpleNamespace(
        history=lambda period, **_: week.tail(int(period.removesuffix("d")))))
    monkeypatch.setitem(__import__("sys").modules, "yfinance", yahoo)
    stored = pd.DataFrame({"symbol": ["X"], "bar_time": [pd.Timestamp("2026-12-18T15:00:00Z")],
                           "open": [100.0], "high": [101.0], "low": [99.0], "close": [100.0]})
    bars = rb.bars_with_recent(stored, rb.fetch_recent_bars({"X": "X"}))
    monkeypatch.setattr(store, "session_bars_5m", lambda s: bars)
    monkeypatch.setattr(store, "session_bars_1h", lambda s: bars.iloc[0:0])
    monkeypatch.setattr(store, "daily_bars_asof", lambda s, t: bars.iloc[0:0])
    assert store.touched_between("X", 110.0, True, "2026-12-21T05:00:00Z", "2026-12-22T15:30:00Z")


BET = ["2026-11-06 15:53:55", "2026-11-06 15:45:20", "2026-11-06 21:00:00", "m1", "Hit $640?",
       "NO", "37.50", "0.740", "28.14", "89.4%", "5.39", "abc"]


def _resolved(prices, status="resolved"):
    return {"umaResolutionStatus": status, "outcomes": '["Yes", "No"]', "outcomePrices": prices,
            "closedTime": "2026-11-06 21:04:06.36125+00"}


WRITTEN = pd.Timestamp("2026-11-06T22:00:00Z")


def _cells(row):
    return rb.table_rows(row)[0]


def test_a_no_that_won_is_paid_a_dollar_a_share():
    cells = _cells(rb.settlement_row(BET, _resolved('["0", "1"]'), WRITTEN))
    assert cells == ["2026-11-06 22:00:00", "2026-11-06 21:04:06", "m1", "No", "37.50", "9.36"]


def test_a_no_that_lost_loses_its_cost():
    assert _cells(rb.settlement_row(BET, _resolved('["1", "0"]'), WRITTEN))[-3:] == ["Yes", "0.00", "-28.14"]


def test_a_yes_is_paid_by_the_first_outcome():
    yes = BET[:5] + ["YES"] + BET[6:]
    assert _cells(rb.settlement_row(yes, _resolved('["1", "0"]'), WRITTEN))[-3:] == ["Yes", "37.50", "9.36"]


def test_a_fifty_fifty_pays_half():
    assert _cells(rb.settlement_row(BET, _resolved('["0.5", "0.5"]'), WRITTEN))[-3:] == ["50-50", "18.75", "-9.39"]


@pytest.mark.parametrize("market", [_resolved('["0.6", "0.4"]'), _resolved('["1", "0"]', status="disputed"),
                                    _resolved('["1", "0"]', status=None)])
def test_an_unresolved_or_disputed_market_gets_no_row(market):
    assert rb.settlement_row(BET, market, WRITTEN) is None


def test_a_market_resolved_without_uma_is_settled():
    market = _resolved('["1", "0"]', status=None) | {"resolutionStatus": "resolved"}
    assert _cells(rb.settlement_row(BET, market, WRITTEN))[-3:] == ["Yes", "0.00", "-28.14"]
    disputed = market | {"umaResolutionStatus": "disputed"}
    assert rb.settlement_row(BET, disputed, WRITTEN) is None


def test_a_bet_stays_unsettled_only_until_its_row_exists():
    bets = HEADER + "| " + " | ".join(BET) + " |\n"
    assert rb.unsettled(bets, HEADER) == [BET]
    assert rb.unsettled(bets, HEADER + rb.settlement_row(BET, _resolved('["0", "1"]'), WRITTEN)) == []


def test_settlements_append_to_their_own_file(repo):
    (repo / rb.SETTLEMENTS).write_text("settlements\n")
    rb.git(repo, "add", rb.SETTLEMENTS)
    rb.git(repo, "commit", "-q", "-m", "more")
    rb.append_to_main(repo, "| 2026 | row |\n", "one", rb.SETTLEMENTS)
    assert (repo / rb.SETTLEMENTS).read_text() == "settlements\n| 2026 | row |\n"
    assert rb.read_main(repo) == HEADER
    assert rb.git(repo, "status", "--porcelain") == ""


def test_the_review_sets_settled_pnl_against_promised_ev(tmp_path):
    import review_proof
    row = "| " + " | ".join(BET) + " |\n"
    other = row.replace("| m1 |", "| m2 |")
    (tmp_path / "BETS.md").write_text(HEADER + row + other)
    (tmp_path / "SETTLEMENTS.md").write_text(
        HEADER + rb.settlement_row(BET, _resolved('["0", "1"]'), WRITTEN)
        + "| 2026-11-06 22:00:00 | 2026-11-06 21:00:00 | m9 | No | 1.00 | 0.50 |\n")
    text = review_proof.review(tmp_path)
    assert "2026-11-06     1     1      28.14        5.39       9.36          1.74" in text
    assert "1 bet(s) open: $28.14 in, $5.39 promised" in text
    assert "settlements with no bet: m9" in text



def _week():
    bet = list(BET)
    bet[4] = "META hit $640 Week of November 2 2026?"
    first = "| " + " | ".join(bet) + " |\n"
    settled = HEADER + rb.settlement_row(bet, _resolved('["0", "1"]'), WRITTEN)
    both = settled + settled.splitlines(keepends=True)[-1].replace("| m1 |", "| m2 |")
    return HEADER + first + first.replace("| m1 |", "| m2 |"), settled, both


AFTER = WRITTEN.to_pydatetime()


def test_a_week_waits_for_its_last_settlement():
    bets, settled, both = _week()
    assert rb.performance.table(bets, settled, AFTER) == rb.performance.HEADER
    row = rb.performance.table(bets, both, AFTER)
    assert ("| 2026-11-06 22:00:00 | 2026-11-06 21:00:00 | 2 | 2 | 0 | 1.8 | 56.28 | 10.78 "
            "| 18.72 | 1.74 | 33.3% |") in row


def test_a_week_waits_for_its_deadline():
    bets, _, both = _week()
    before = WRITTEN.replace(hour=20).to_pydatetime()
    assert rb.performance.table(bets, both, before) == rb.performance.HEADER


def test_only_weekly_markets_make_a_week():
    bets, _, both = _week()
    monthly = bets.replace("Week of November 2 2026", "in November")
    assert rb.performance.table(monthly, both, AFTER) == rb.performance.HEADER


def test_performance_md_starts_on_main_and_only_grows(repo, monkeypatch):
    bets, _, both = _week()
    (repo / rb.SETTLEMENTS).write_text(both)
    (repo / rb.BETS).write_text(bets)
    rb.git(repo, "add", rb.BETS, rb.SETTLEMENTS)
    rb.git(repo, "commit", "-q", "-m", "bets")
    monkeypatch.setattr(rb, "REPO", repo)
    rb.record_performance()
    rb.record_performance()
    text = (repo / rb.PERFORMANCE).read_text()
    assert text.startswith(rb.performance.HEADER) and text.count("| 2026-11-06 21:00:00 |") == 1
    assert rb.git(repo, "status", "--porcelain") == ""
    assert rb.git(repo, "log", "--format=%s", "-1") == "1 week(s) of performance"


# ----------------------------------------------------------- the second read


@pytest.fixture
def cycle_with_bets(synthetic_store):
    """A synthetic cycle on which the MVP bets, its config and those bets."""
    import store
    from pipeline import config as configs
    config = configs.load("mvp")
    for cycle_id in store.session_cycles("2026-09-16"):
        try:
            bets, now = rb.decide(cycle_id, config, set())
        except rb.NotReady:
            continue
        if bets:
            return cycle_id, config, bets, now
    pytest.fail("no synthetic cycle has a bet")


def _second_read(change=0.0, seconds=20, touched=()):
    def read(cycle, wanted):
        ids = set(wanted["market_id"]) - set(touched)
        asks = cycle.asks[cycle.asks["market_id"].astype(str).isin(ids)].copy()
        asks["price"] += change
        return asks, ids, cycle.now + pd.Timedelta(seconds=seconds)
    return read


def _bought(bets):
    return {(b.market_id, b.side, round(b.cost_usd, 9)) for b in bets}


def test_unchanged_books_keep_every_bet_at_the_time_of_the_second_read(cycle_with_bets):
    cycle_id, config, first, now = cycle_with_bets
    again, when = rb.decide(cycle_id, config, set(), second_read=_second_read())
    assert _bought(again) == _bought(first)
    assert when == now + pd.Timedelta(seconds=20) and {b.entry_at for b in again} == {when}


def test_a_bet_whose_price_ran_away_or_barrier_was_touched_is_not_recorded(cycle_with_bets):
    cycle_id, config, first, _ = cycle_with_bets
    assert rb.decide(cycle_id, config, set(), second_read=_second_read(change=0.5))[0] == []
    gone = first[0].market_id
    left, _ = rb.decide(cycle_id, config, set(), second_read=_second_read(touched=[gone]))
    assert _bought(left) == {b for b in _bought(first) if b[0] != gone}


def test_a_second_read_long_after_the_first_records_nothing(cycle_with_bets):
    cycle_id, config, _, _ = cycle_with_bets
    with pytest.raises(rb.NotReady):
        rb.decide(cycle_id, config, set(), second_read=_second_read(seconds=600))


@pytest.mark.parametrize("kind, level, live, touched", [
    ("hit_up", 110.0, (105, 109, 95), False),
    ("hit_up", 110.0, (110, 110, 95), True),
    ("hit_up", 110.0, (105, 111, 95), True),        # printed and came back
    ("hit_up", 107.0, (105, 108, 95), False),       # the day's high was there before the cycle
    ("hit_down", 90.0, (95, 109, 91), False),
    ("hit_down", 90.0, (95, 109, 89), True),
    ("hit_down", 90.0, (89, 109, 89), True),
])
def test_a_touch_between_the_reads_is_seen(kind, level, live, touched):
    from types import SimpleNamespace
    market = SimpleNamespace(contract_type=kind, level=level, day_high=108.0, day_low=92.0)
    assert rb.touched_since(market, dict(zip(("last_price", "high", "low"), live))) is touched


def test_without_a_first_live_read_a_high_beyond_the_barrier_counts_as_touched():
    """One cycle came without Tiingo rows: its frame has no `day_high` at all."""
    from types import SimpleNamespace
    market = SimpleNamespace(contract_type="hit_up", level=110.0)
    live = {"last_price": 105.0, "low": 95.0}
    assert rb.touched_since(market, {**live, "high": 111.0}) is True
    assert rb.touched_since(market, {**live, "high": 108.0}) is False


def test_a_push_that_hangs_is_given_up_and_left_for_the_next_run(monkeypatch, capsys):
    """It holds the lock every later cycle waits for."""
    def git(repo, *args, timeout=None, **kwargs):
        if args[0] == "push":
            assert timeout and timeout <= 60
            raise rb.subprocess.TimeoutExpired("git push", timeout)
        return "1"                                         # main is one commit ahead
    monkeypatch.setattr(rb, "git", git)
    rb.push("anywhere")
    assert "will retry" in capsys.readouterr().err


def test_the_second_read_never_switches_to_the_other_side_of_a_market(cycle_with_bets):
    """The side chosen on the first read is gone and the other one nearly free."""
    cycle_id, config, first, _ = cycle_with_bets
    chosen = {(b.market_id, 0 if b.side == "YES" else 1) for b in first}

    def sides_reversed(cycle, wanted):
        asks, ids, when = _second_read()(cycle, wanted)
        was_chosen = [pair in chosen for pair in zip(asks["market_id"], asks["outcome_index"])]
        return asks.assign(price=[0.99 if c else 0.02 for c in was_chosen]), ids, when
    assert rb.decide(cycle_id, config, set(), second_read=sides_reversed)[0] == []


def test_the_second_read_takes_the_asks_of_the_untouched_markets_only(monkeypatch):
    from types import SimpleNamespace
    books = pd.DataFrame({"market_id": ["1", "1", "2", "2"], "outcome_index": [0, 1, 0, 1],
                          "token_id": ["1Y", "1N", "2Y", "2N"]})
    wanted = pd.DataFrame({"market_id": ["1", "2"], "ticker": ["NVDA", "PLTR"], "level": 110.0,
                           "contract_type": "hit_up", "day_high": 108.0, "day_low": 95.0})
    live = [{"symbol": "NVDA", "last_price": 105.0, "high": 108.0, "low": 95.0},
            {"symbol": "PLTR", "last_price": 105.0, "high": 110.5, "low": 95.0}]
    asked = []

    class FakeHttp:
        def __init__(self, deadline):
            pass

        def post(self, url, json, **kwargs):
            asked.extend(row["token_id"] for row in json)
            return [{"asset_id": row["token_id"], "timestamp": "1767020000000",
                     "bids": [{"price": "0.30", "size": "50"}],
                     "asks": [{"price": "0.42", "size": "50"}, {"price": "0.40", "size": "50"}]}
                    for row in json]

    monkeypatch.setattr(rb, "Http", FakeHttp)
    monkeypatch.setattr(rb, "fetch_live", lambda http, cycle_id: live)
    asks, untouched, _ = rb.reread(SimpleNamespace(id="c", books=books), wanted)
    assert untouched == {"1"} and sorted(asked) == ["1N", "1Y"]          # PLTR reached 110
    assert set(asks["market_id"]) == {"1"} and set(asks["price"]) == {0.40, 0.42}


@pytest.fixture
def recorder(cycle_with_bets, monkeypatch):
    """`record_cycle` on the synthetic store, with nothing fetched, committed or pushed."""
    import store
    cycle_id, _, first, _ = cycle_with_bets
    table, written = {"text": ""}, []
    fresh = store.bars_5m().copy()
    monkeypatch.setattr(store, "bars_5m", store.bars_5m)       # record_cycle replaces it
    monkeypatch.setattr(rb, "CONFIG", "mvp")
    monkeypatch.setattr(rb, "VALIDATION", None)
    monkeypatch.setattr(rb, "fetch_recent_bars", lambda symbols: fresh)
    monkeypatch.setattr(rb, "read_main", lambda *a, **k: table["text"])
    monkeypatch.setattr(rb, "reread", _second_read())
    monkeypatch.setattr(rb, "git", lambda *a, **k: "abc123")
    monkeypatch.setattr(rb, "push", lambda repo: None)
    monkeypatch.setattr(rb, "questions_for", lambda ids: {})   # made-up markets have no wording
    monkeypatch.setattr(rb, "append_to_main", lambda repo, rows, message, *a: written.append(rows))

    def record(text="", bars=None):
        table["text"], written[:] = text, []
        if bars is not None:
            monkeypatch.setattr(rb, "fetch_recent_bars", lambda symbols: bars)
        store.session_bars_5m.cache_clear()                    # live, each cycle is a new process
        rb.record_cycle(cycle_id)
        return {(row[3], row[5]) for row in rb.table_rows("".join(written))}
    return record, first, fresh


def test_a_cycles_bets_are_written_and_a_market_already_bet_on_is_not_bought_again(recorder):
    record, first, _ = recorder
    rows = record()
    assert rows == {(b.market_id, b.side) for b in first}
    held = rb.table_row(first[0], "2026-09-16T14:00:00Z", "abc", "held")
    assert record(held) == {(b.market_id, b.side) for b in first[1:]}


def test_a_ticker_whose_bars_are_behind_is_left_out(recorder):
    record, first, fresh = recorder
    behind = {b.ticker for b in first[:1]}
    late = fresh["symbol"].isin(behind) & (fresh["bar_time"] >= pd.Timestamp("2026-09-16T00:00Z"))
    assert record(bars=fresh[~late]) == {(b.market_id, b.side) for b in first
                                         if b.ticker not in behind}


def test_a_touch_only_the_fresh_bars_show_stops_the_bet(recorder):
    """The store's bars end the evening before, so today's touch is only in the fetch."""
    record, first, fresh = recorder
    bet = first[0]
    today = (fresh["symbol"] == bet.ticker) & (fresh["bar_time"] >= bet.entry_at.floor("D"))
    high_or_low = "high" if bet.contract_type == "hit_up" else "low"
    fresh.loc[fresh.index[today][0], high_or_low] = bet.level
    assert (bet.market_id, bet.side) not in record(bars=fresh)


def test_a_cycles_bets_are_checked_on_the_second_read(recorder, monkeypatch):
    record, first, _ = recorder
    gone = first[0].market_id
    monkeypatch.setattr(rb, "reread", _second_read(touched=[gone]))
    assert record() == {(b.market_id, b.side) for b in first if b.market_id != gone}


def test_a_git_command_that_hangs_is_cut_off(tmp_path):
    with pytest.raises(subprocess.TimeoutExpired):
        rb.git(tmp_path, "-c", "alias.hang=!sleep 5", "hang", timeout=0.2)


def test_the_live_book_keeps_the_rules_decided_for_it():
    from pipeline import config as configs
    live = configs.load(rb.CONFIG)
    assert {"opening", "touch_pending", "deadline_day", "vol_jump", "earnings_gap",
            "earnings_inside", "quote_ahead_of_book"} <= set(live["gates"]["drop"])
    assert (live["gates"]["opening_minutes"], live["gates"]["max_rel_vol_change"]) == (30, 0.041)
    assert (live["bar"]["min_ev"], live["bar"]["dear_min_ev"], live["bar"]["min_ev_worst"],
            live["bar"]["min_roi"]) == (0.02, 0.03, 0.015, 0)
    assert live["sizing"] == {"use": "fixed_shares", "shares": 1}

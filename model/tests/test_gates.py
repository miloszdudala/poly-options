"""The gates, inputs and fee of a live bet, one at a time: each test fails if its
rule is switched off or turned round."""
from __future__ import annotations

import shutil

import numpy as np
import pandas as pd
import pytest

import lab
import store
import synthetic
from pipeline import config as configs, gates, offers
from pipeline.core import Cycle

NOW = pd.Timestamp("2026-09-16T16:00:00Z")
CYCLE_DAY = "2026-09-16"


def test_a_vol_that_moved_or_has_no_earlier_reading_is_a_jump():
    m = pd.DataFrame({"vol_cal": [0.50, 0.50, 0.50, 0.50, np.nan],
                      "vol_before": [0.49, 0.47, 0.53, np.nan, 0.50]})
    assert gates.vol_jump(m, None, {"max_rel_vol_change": 0.041}).tolist() \
        == [False, True, True, True, True]


def test_a_chain_newer_than_the_book_is_not_traded_on():
    m = pd.DataFrame({"quote_age_s": [900.0, 0.0, -1.0]})
    assert gates.quote_ahead_of_book(m, None, {}).tolist() == [False, False, True]


@pytest.mark.parametrize("report,expiry_close,blocked", [
    ("2026-09-22T20:00Z", "2026-09-25T20:00Z", True),     # the expiry's vol holds a report
    ("2026-09-28T20:00Z", "2026-09-25T20:00Z", False),    # it comes after the expiry
    ("2026-09-22T20:00Z", "2026-09-18T20:00Z", False),    # expiry at the deadline: no gap
])
def test_a_report_between_the_deadline_and_the_expiry_blocks(monkeypatch, report, expiry_close,
                                                             blocked):
    monkeypatch.setattr(store, "earnings_between",
                        lambda ticker, start, end, as_of=None: start < pd.Timestamp(report) <= end)
    m = pd.DataFrame({"ticker": ["NVDA"], "deadline": [pd.Timestamp("2026-09-18T20:00Z")],
                      "expiry_close": [pd.Timestamp(expiry_close)], "fetched_at_utc": [NOW]})
    assert gates.earnings_gap(m, None, {}).tolist() == [blocked]


def test_a_report_counts_from_the_moment_it_was_known(monkeypatch):
    """The markets of one ticker share the look-up only when they ask at the same time."""
    monkeypatch.setattr(store, "earnings_between", lambda *a, as_of=None: as_of >= NOW)
    m = pd.DataFrame({"ticker": "NVDA", "deadline": pd.Timestamp("2026-09-18T20:00Z"),
                      "expiry_close": pd.Timestamp("2026-09-25T20:00Z"),
                      "fetched_at_utc": [NOW - pd.Timedelta(hours=1), NOW]})
    assert gates.earnings_inside(m, None, {}).tolist() == [False, True]
    assert gates.earnings_gap(m, None, {}).tolist() == [False, True]


@pytest.mark.parametrize("watched_from,day_high,touched", [
    ("2026-09-14T13:30Z", 191.0, True),      # the day's high is beyond a market watched all day
    ("2026-09-14T13:30Z", 189.0, False),
    ("2026-09-16T15:00Z", 191.0, False),     # created after the open: the high may be older
])
def test_the_live_day_high_counts_when_the_bars_do_not_show_it_yet(monkeypatch, watched_from,
                                                                   day_high, touched):
    monkeypatch.setattr(store, "watch_start_for", lambda *a: pd.Timestamp(watched_from))
    monkeypatch.setattr(store, "touched_between", lambda *a: False)
    m = pd.DataFrame({"market_id": ["1"], "ticker": ["NVDA"], "contract_type": ["hit_up"],
                      "level": [190.0], "spot": [185.0], "period": ["weekly"], "gate": [None],
                      "deadline": [pd.Timestamp("2026-09-18T20:00Z")], "fetched_at_utc": [NOW],
                      "day_high": [day_high], "day_low": [180.0], "fair": [0.3]})
    assert gates.touch_pending(m, None, {}).tolist() == [touched]
    assert m["fair"].tolist() == [1.0 if touched else 0.3]


def test_the_fee_is_the_markets_own_schedule_or_the_configs_rate(monkeypatch):
    schedules = {"stock": (0.05, 1.0), "free": (0.0, 1.0)}
    monkeypatch.setattr(store, "poly_fee_at", lambda market_id, now: schedules.get(market_id))
    fee = offers.polymarket_fee({"rate": 0.04})
    assert fee(0.5, "stock", NOW) == pytest.approx(0.0125)
    assert fee(0.9, "stock", NOW) == pytest.approx(0.0045)
    assert fee(0.5, "free", NOW) == 0.0
    assert fee(0.5, "never recorded", NOW) == pytest.approx(0.01)


# ------------------------------------------------- on the synthetic store


def test_the_live_price_wins_over_the_bars(synthetic_store, monkeypatch):
    cycle_id = store.session_cycles(CYCLE_DAY)[0]
    live = pd.DataFrame({"symbol": ["NVDA"], "last_price": [181.25], "high": [182.0],
                         "low": [179.0], "fetched_at_utc": [NOW]})
    monkeypatch.setattr(store, "live_quotes", lambda cycle_id: live)
    frame = lab.inspect(configs.load("mvp"), cycle_id).set_index("ticker")
    assert set(frame.loc["NVDA", "spot"]) == {181.25}
    assert set(frame.loc["NVDA", "spot_source"]) == {"tiingo"}
    assert set(frame.loc["PLTR", "spot_source"]) == {"bar_5m"}


def test_moneyness_is_measured_against_the_chains_own_price(synthetic_store):
    """The chain is minutes old: its strikes belong with the price it was quoted at."""
    cycle_id = store.session_cycles(CYCLE_DAY)[0]
    frame = lab.inspect(configs.load("mvp"), cycle_id)
    quoted = Cycle(cycle_id, ("hit_up", "hit_down")).cboe_spot()
    assert (frame["s_quote"] == frame["ticker"].map(quoted)).all()
    assert (frame["s_quote"] != frame["spot"]).any()


def test_the_fair_lies_between_the_ends_of_the_option_quotes(synthetic_store):
    config = configs.load("mvp", ["gates.quote_ends=true"])
    frame = pd.concat(lab.inspect(config, c) for c in store.session_cycles(CYCLE_DAY))
    frame = frame[frame["tradeable"].astype(bool)]
    assert len(frame) and (frame["fair_bid"] < frame["fair_ask"]).all()
    assert (frame["fair"] >= frame["fair_bid"] - 1e-9).all()
    assert (frame["fair"] <= frame["fair_ask"] + 1e-9).all()


@pytest.mark.parametrize("status,seconds,kept", [
    ("ok", 120.0, True), ("truncated", 120.0, False), ("ok", 9999.0, False)])
def test_a_run_that_was_cut_short_or_dragged_on_is_not_replayed(synthetic_store, synthetic_root,
                                                                tmp_path, status, seconds, kept):
    root = tmp_path / "with_runs"
    shutil.copytree(synthetic_root, root)
    cycles = store.session_cycles(CYCLE_DAY)
    stamp = "2026-09-16T14:00:00Z"
    synthetic._write(root, "runs", [{
        "cycle_id": cycles[0], "fetched_at_utc": stamp, "job": "snapshot",
        "started_at_utc": stamp, "ended_at_utc": stamp, "duration_seconds": seconds,
        "status": status, "failure_count": 0}], CYCLE_DAY)
    store.use(root)
    assert store.session_cycles(CYCLE_DAY) == (cycles if kept else cycles[1:])

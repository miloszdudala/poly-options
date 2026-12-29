"""Which option rows a cycle is priced from."""
import pandas as pd
import pytest

import store


def _row(cycle, source, contract, volume, last_trade, bid=1.0):
    return {"cycle_id": cycle, "fetched_at_utc": "2026-12-23T15:30:00+00:00", "source": source,
            "underlying": "NVDA", "contract_symbol": contract, "option_type": "call",
            "expiry": "2026-12-24", "strike": 130.0, "bid": bid, "ask": bid + 0.1,
            "last_price": 1.0, "last_trade_time_utc": last_trade, "volume": volume,
            "open_interest": 10.0, "source_iv": None, "source_delta": None}


def test_yfinance_is_read_only_without_another_source_and_stale_volume_is_zero(tmp_path):
    yahoo, both = "20261223T153000Z-aaaaaa", "20261223T223000Z-bbbbbb"
    rows = [_row(yahoo, "yfinance", "NVDA261224C00130000", 50.0, "2026-12-23T15:14:00+00:00"),
            # last traded the day before: its volume is not today's, and with
            # open interest under 100 the contract is not worth believing
            _row(yahoo, "yfinance", "NVDA261224C00140000", 50.0, "2026-12-22T20:59:00+00:00"),
            _row(yahoo, "yfinance", "NVDA261224C00150000", 50.0, None),
            _row(both, "nasdaq", "NVDA261224C00130000", 7.0, None),
            _row(both, "yfinance", "NVDA261224C00135000", 50.0, "2026-12-23T20:59:00+00:00")]
    folder = tmp_path / "option_quotes" / "date=2026-12-23"
    folder.mkdir(parents=True)
    pd.DataFrame(rows).to_parquet(folder / "part.parquet", index=False)
    before = store.ROOT
    try:
        store.use(tmp_path)
        chain = store.option_chain(yahoo)
        assert chain["contract_symbol"].tolist() == ["NVDA261224C00130000"]
        assert chain["volume"].tolist() == [50.0]
        assert store.quote_times(yahoo)["NVDA"] == pd.Timestamp("2026-12-23T15:14:00+00:00")
        assert store.option_chain(both)["contract_symbol"].tolist() == ["NVDA261224C00130000"]
        assert store.option_chain(both)["volume"].tolist() == [7.0]
    finally:
        store.use(before)


def test_a_question_about_one_cycle_opens_only_its_own_days_files(tmp_path):
    cycle, elsewhere = "20261223T153000Z-aaaaaa", "20261222T153000Z-cccccc"
    day, other = (tmp_path / "option_quotes" / f"date={d}" for d in ("2026-12-23", "2026-12-22"))
    day.mkdir(parents=True), other.mkdir()
    row = _row(cycle, "yfinance", "NVDA261224C00130000", 50.0, "2026-12-23T15:14:00+00:00")
    pd.DataFrame([row]).to_parquet(day / "part.parquet", index=False)
    broken = other / "part.parquet"
    broken.write_bytes(b"not a parquet file")            # reading it at all would raise
    before = store.ROOT
    try:
        store.use(tmp_path)
        assert store.option_chain(cycle)["contract_symbol"].tolist() == ["NVDA261224C00130000"]
        broken.unlink()
        assert store.option_chain(elsewhere).empty       # no files for that day: no rows, no error
    finally:
        store.use(before)


def test_the_chains_stock_price_is_the_one_at_its_own_time(monkeypatch):
    """Between the open and the close of the bar the options were quoted in,
    but never a close that had not happened yet."""
    bars = pd.DataFrame({"symbol": "NVDA", "open": [100.0, 101.0], "close": [101.0, 103.0],
                         "bar_time": pd.to_datetime(["2026-12-28T15:30Z", "2026-12-28T15:35Z"])})
    monkeypatch.setattr(store, "bars_5m", lambda: bars)
    times = pd.Series(pd.to_datetime(["2026-12-28T15:36:30Z", "2026-12-28T15:32:30Z",
                                      "2026-12-28T15:30:00Z", "2026-12-28T18:00:00Z"]))
    symbols = pd.Series(["NVDA"] * 4)
    after = store.price_inside_bar(times, symbols, "2026-12-28T15:50Z")
    assert after.tolist()[:3] == pytest.approx([101.6, 100.5, 100.0]) and pd.isna(after[3])
    during = store.price_inside_bar(times, symbols, "2026-12-28T15:39Z")
    assert during.tolist()[:3] == pytest.approx([101.0, 100.5, 100.0])

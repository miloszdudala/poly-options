"""The long-dated lane: what it picks, what it stores, and that it keeps to itself."""
import plistlib
from pathlib import Path

import pandas as pd
import pytest

import far
import storage
from config import load_yaml

CFG = load_yaml("far.yaml")


@pytest.mark.parametrize("title,asset", [
    ("When will Bitcoin hit $100k?", "BTC"),
    ("S&P 500 bear market by...?", "SPX"),
    ("Crude Oil all time high by...?", "USO"),
    ("NVIDIA above Jensen-return close ($165.05) by...?", "NVDA"),
    ("Largest company end of January 2027?", "TOP"),
    ("What price will Gold hit in 2027?", "GLD"),
    ("Will Satoshi move any Bitcoin by...?", None),             # an asset, but no price
    ("H100 average rental price in January 2027?", None),       # a price, but no options
    ("OpenAI IPO closing market cap above ___ ?", None),
])
def test_an_event_needs_a_price_and_an_asset_with_options(title, asset):
    assert far.asset_of(title, CFG) == asset


def test_the_expiries_on_either_side_of_a_deadline():
    listed = ["2027-04-16", "2027-03-19", "2026-12-31", "2027-03-31"]
    assert far.around(listed, {"2027-03-31"}) == ["2027-03-19", "2027-03-31"]
    assert far.around(listed, {"2027-04-01"}) == ["2027-03-31", "2027-04-16"]
    assert far.around(listed, {"2027-12-31"}) == ["2027-04-16"]         # none reaches that far


def test_a_market_ending_at_midnight_new_york_ends_on_the_day_before():
    ends = ["2027-04-01T04:00:00Z", "2027-01-01T05:00:00Z", None]
    markets = [{"ticker": "SPX", "end_date": e} for e in ends]
    markets.append({"ticker": "BTC", "end_date": "2027-07-01T04:00:00Z"})
    assert far.deadline_days(markets, {"SPX"}) == {"2027-03-31", "2026-12-31"}


QUOTE = {"bid_price": 0.05, "ask_price": 0.06, "mark_iv": 58.5, "underlying_price": 48500.0,
         "creation_timestamp": 1798557044000}
DERIBIT = {"BTC": ["BTC-25JUN27-100000-C"], "USDC": ["SOL_USDC-26MAR27-62d5-P"]}


def test_deribit_names_are_read_with_their_unit():
    coin, usd = (far.deribit_options({"result": [QUOTE | {"instrument_name": n}]}, "c")[0]
                 for n in ("BTC-25JUN27-100000-C", "SOL_USDC-26MAR27-62d5-P"))
    assert (coin["underlying"], coin["expiry"], coin["strike"], coin["option_type"],
            coin["price_unit"]) == ("BTC", "2027-06-25", 100000.0, "call", "coin")
    assert (usd["underlying"], usd["strike"], usd["option_type"],
            usd["price_unit"]) == ("SOL", 62.5, "put", "usd")
    assert coin["source_iv"] == 0.585 and coin["source_quote_time_utc"].startswith("2026-12-29T15:10:44")


class Venues:
    """Polymarket and Deribit, in memory. `walks` counts the walks of the events."""

    def __init__(self, titles, up=True):
        self.titles, self.up, self.walks, self.failures = titles, up, 0, []

    def past_deadline(self):
        return False

    def get(self, url, identifier=None, params=None, **_):
        if "deribit" in url:
            return {"result": [QUOTE | {"instrument_name": n} for n in DERIBIT[params["currency"]]]}
        self.walks += 1
        return {"events": [{"slug": t, "title": t, "markets": [
            {"id": t, "question": t, "outcomes": '["Yes", "No"]', "clobTokenIds": f'["{t}-y", "{t}-n"]',
             "endDate": "2027-07-01T04:00:00Z", "closed": False, "acceptingOrders": True}]}
            for t in self.titles]} if self.up else None

    def post(self, url, json=None, **_):
        return [{"asset_id": t["token_id"], "bids": [{"price": "0.10", "size": "50"}],
                 "asks": [{"price": "0.12", "size": "70"}]} for t in json]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "PARQUET_DIR", tmp_path / "parquet")
    monkeypatch.setattr(storage, "META_DIR", tmp_path / "meta")
    monkeypatch.setattr(far, "is_regular_hours", lambda: False)         # no Yahoo here
    return tmp_path


BTC, SOL, SPX = "When will Bitcoin hit $100k?", "When will Solana hit $150?", "S&P 500 bear market by...?"


def rows(store, table):
    return pd.concat([pd.read_parquet(f) for f in (store / "parquet" / table).rglob("*.parquet")])


def test_a_read_fills_its_own_tables_and_touches_no_other(store):
    storage.write_meta("poly_markets_latest", {"markets": [{"event_slug": SPX}]})
    venues, counts = Venues([BTC, SOL, SPX, "Will Satoshi move any Bitcoin by...?"]), {}
    far.collect(venues, "20261229T150300Z-aaaaaa", counts)
    assert set(rows(store, "far_markets").ticker) == {"BTC", "SOL"}     # SPX is read elsewhere
    books = rows(store, "far_books")
    assert set(books.market_id) == {BTC, SOL} and len(books) == 2 * 2 * 2
    assert set(rows(store, "far_options").underlying) == {"BTC", "SOL"}
    assert {p.name for p in (store / "parquet").iterdir()} == {"far_markets", "far_books", "far_options"}
    assert {p.stem for p in (store / "meta").iterdir()} == {"poly_markets_latest", "far_markets_latest"}


def test_the_events_are_walked_once_a_day_and_a_failed_walk_keeps_the_old_list(store):
    first = Venues([BTC])
    for hour in ("15", "16"):
        far.collect(first, f"20261229T{hour}0300Z-aaaaaa", {})
    assert first.walks == 1 and len(rows(store, "far_markets")) == 1
    down, counts = Venues([], up=False), {}
    far.collect(down, "20261230T000300Z-aaaaaa", counts)
    assert counts["markets"] == 1
    back = Venues([BTC, SOL])                                           # and it is tried again
    far.collect(back, "20261230T010300Z-aaaaaa", {})
    assert back.walks == 1 and set(rows(store, "far_markets").ticker) == {"BTC", "SOL"}


def test_yahoo_stops_when_the_time_is_up_and_keeps_what_it_has(monkeypatch):
    """The read must be over before the next live cycle, which needs Yahoo too."""
    import yfinance

    quotes = pd.DataFrame([{"contractSymbol": "X", "strike": 100.0, "bid": 1.0, "ask": 1.2,
                            "lastTradeDate": pd.Timestamp("2026-12-29T15:00Z")}])
    asked = []

    class Ticker:
        options = ("2027-03-19", "2027-04-16")

        def __init__(self, symbol):
            pass

        def option_chain(self, expiry):
            asked.append(expiry)
            return type("Chain", (), {"calls": quotes, "puts": quotes,
                                      "underlying": {"regularMarketPrice": 101.0}})

    monkeypatch.setattr(yfinance, "Ticker", Ticker)
    monkeypatch.setattr(far, "yf_pause", lambda: None)
    http = Venues([])
    http.past_deadline = lambda: bool(asked)
    got = far.yahoo_options(http, "^SPX", {"2027-03-31"}, "c")
    assert asked == ["2027-03-19"] and [r["option_type"] for r in got] == ["call", "put"]
    assert {r["underlying"] for r in got} == {"SPX"} and got[0]["underlying_price"] == 101.0
    assert [f["error"] for f in http.failures] == ["no time left"]


def test_the_job_falls_between_two_live_cycles():
    folder = Path(__file__).resolve().parents[2] / "scheduling"
    settings = plistlib.loads((folder / "com.polyoptions.far.plist").read_bytes())
    assert settings["Label"] == "com.polyoptions.far"
    assert settings["ProgramArguments"][1:] == ["__REPO__/data/src/far.py"]
    start = settings["StartCalendarInterval"]["Minute"] % 5 * 60
    assert start >= 120 and start + far.MAX_SECONDS < 300

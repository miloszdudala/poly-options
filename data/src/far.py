"""Long-dated price markets ("will Bitcoin hit $100k by June 30?") and the
options they can be compared with. One read an hour, by launchd:

    python data/src/far.py

A lane of its own: its schedule, its settings (`config/far.yaml`) and its tables
(`far_*`) are shared with nothing, so it can neither slow nor break the
five-minute cycle the bets are made on, and is dropped by deleting it. It only
collects: no model reads these tables yet (2026-12-29).

| table | what |
|---|---|
| `far_markets` | the markets, their rules and fees, once a day |
| `far_books` | both sides of their books, every read |
| `far_options` | the options: Deribit every read, Yahoo at `yahoo_hours` |
| `far_runs` | one row a read: how long it took, how much came, what failed |

Deribit quotes BTC and ETH options in coin, against the forward of that expiry
(`underlying_price`); its other options, and Yahoo's, are in dollars.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import traceback

import pandas as pd
import pyarrow as pa

import schemas
from config import ensure_dirs, load_yaml, markets_cfg
from poly_books import collect_books
from poly_discover import market_row
from storage import read_meta, write_meta, write_table
from util import (Http, get_logger, is_regular_hours, market_tz, new_cycle_id, now_utc,
                  parse_iso, steady_seconds, utc_iso, yf_pause)

log = get_logger("far")
MAX_SECONDS = 110           # begun at :03, after a live cycle, and over before the next at :05
DERIBIT = "https://www.deribit.com/api/v2/public/get_book_summary_by_currency"

schemas.SCHEMAS["far_markets"] = schemas.SCHEMAS["poly_markets"]
schemas.SCHEMAS["far_books"] = schemas.SCHEMAS["poly_books"]
schemas.SCHEMAS["far_runs"] = schemas.SCHEMAS["runs"]
schemas.SCHEMAS["far_options"] = (schemas.SCHEMAS["option_quotes"]
                                  .append(pa.field("underlying_price", schemas.F))
                                  .append(pa.field("price_unit", schemas.S)))


def asset_of(title: str, cfg: dict) -> str | None:
    """The asset an event is about, or None when it is not one of ours."""
    if re.search(cfg["skip"], title, re.I) or not re.search(cfg["title"], title, re.I):
        return None
    return next((name for name, a in cfg["assets"].items()
                 if re.search(a["words"], title, re.I)), None)


def find_markets(http: Http, cycle_id: str, cfg: dict) -> list[dict]:
    """Today's long-dated markets: walked once a day, then remembered."""
    today = cycle_id[:8]
    known = read_meta("far_markets_latest") or {}
    if known.get("day") == today:
        return known["markets"]
    now = now_utc()
    span = {f"end_date_{side}": (now + dt.timedelta(days=cfg[f"{side}_days"]))
            .strftime("%Y-%m-%dT%H:%M:%SZ") for side in ("min", "max")}
    elsewhere = {m["event_slug"] for m in
                 (read_meta("poly_markets_latest") or {}).get("markets", [])}
    rows, cursor = [], None
    while True:
        page = http.get(f"{markets_cfg()['polymarket']['gamma_base']}/events/keyset",
                        venue="polymarket", identifier="far_events",
                        params={"closed": "false", "limit": 100, **span,
                                **({"after_cursor": cursor} if cursor else {})})
        if page is None:                        # yesterday's list still has nearly all of them
            return known.get("markets", [])
        for event in page.get("events") or []:
            asset = asset_of(event.get("title") or "", cfg)
            if asset and event.get("slug") not in elsewhere:
                rows += [market_row(event, m, cycle_id) | {"ticker": asset, "period": "far"}
                         for m in event.get("markets") or []]
        cursor = page.get("next_cursor")
        if not cursor or not page.get("events"):
            break
    rows = [r for r in rows if not r.get("closed")]
    write_table("far_markets", rows)
    write_meta("far_markets_latest", {"day": today, "markets": rows})
    return rows


def deadline_days(markets: list[dict], assets: set[str]) -> set[str]:
    """The New York days on which these assets' markets end."""
    ends = (parse_iso(m["end_date"]) for m in markets if m["ticker"] in assets and m["end_date"])
    return {(e - dt.timedelta(minutes=1)).astimezone(market_tz()).date().isoformat() for e in ends}


def around(expiries: list[str], days: set[str]) -> list[str]:
    """For each day, the last expiry before it and the first on or after it."""
    listed = sorted(expiries)
    near = set()
    for day in days:
        near.update([e for e in listed if e < day][-1:] + [e for e in listed if e >= day][:1])
    return sorted(near)


def yahoo_options(http: Http, symbol: str, days: set[str], cycle_id: str) -> list[dict]:
    import yfinance as yf

    rows, ticker = [], yf.Ticker(symbol)
    try:
        for expiry in around(list(ticker.options or []), days):
            if http.past_deadline():
                raise TimeoutError("no time left")
            yf_pause()
            chain = ticker.option_chain(expiry)
            quote = getattr(chain, "underlying", None) or {}
            stamp = quote.get("regularMarketTime")
            both = pd.concat([chain.calls.assign(option_type="call"),
                              chain.puts.assign(option_type="put")])
            both = both.astype(object).where(both.notna(), None).rename(columns={
                "contractSymbol": "contract_symbol", "lastPrice": "last_price",
                "openInterest": "open_interest", "impliedVolatility": "source_iv",
                "inTheMoney": "in_the_money"})
            for r in both.to_dict("records"):
                traded = r.pop("lastTradeDate", None)
                rows.append(r | {
                    "cycle_id": cycle_id, "fetched_at_utc": utc_iso(), "source": "yfinance",
                    "symbol": symbol.lstrip("^"), "underlying": symbol.lstrip("^"),
                    "expiry": expiry, "price_unit": "usd",
                    "last_trade_time_utc": traded.isoformat() if traded is not None else None,
                    "underlying_price": quote.get("regularMarketPrice"),
                    "source_quote_time_utc": utc_iso(dt.datetime.fromtimestamp(
                        stamp, dt.timezone.utc)) if stamp else None})
    except Exception as exc:            # one symbol must not cost the others
        http.failures.append({"venue": "yfinance", "identifier": symbol,
                              "url": f"yf:{symbol}", "error": str(exc),
                              "failed_at_utc": utc_iso()})
    return rows


def deribit_options(payload: dict | None, cycle_id: str) -> list[dict]:
    """Rows from one currency's book summary, e.g. BTC-25JUN27-100000-C or
    SOL_USDC-26MAR27-62d5-P (a `d` is the decimal point)."""
    rows = []
    for x in (payload or {}).get("result") or []:
        name, day, strike, kind = x["instrument_name"].split("-")
        rows.append({
            "cycle_id": cycle_id, "fetched_at_utc": utc_iso(), "source": "deribit",
            "symbol": name, "underlying": name.split("_")[0],
            "contract_symbol": x["instrument_name"],
            "option_type": {"C": "call", "P": "put"}[kind],
            "expiry": dt.datetime.strptime(day, "%d%b%y").date().isoformat(),
            "strike": float(strike.replace("d", ".")),
            "bid": x.get("bid_price"), "ask": x.get("ask_price"), "last_price": x.get("last"),
            "volume": x.get("volume"), "open_interest": x.get("open_interest"),
            "source_iv": x["mark_iv"] / 100 if x.get("mark_iv") else None,
            "source_theo": x.get("mark_price"),
            "source_quote_time_utc": utc_iso(dt.datetime.fromtimestamp(
                x["creation_timestamp"] / 1000, dt.timezone.utc)),
            "underlying_price": x.get("underlying_price"),
            "price_unit": "usd" if "_" in name else "coin"})
    return rows


def collect(http: Http, cycle_id: str, counts: dict) -> None:
    cfg = load_yaml("far.yaml")
    markets = find_markets(http, cycle_id, cfg)
    counts["markets"] = len(markets)
    counts.update(collect_books(http, markets, cycle_id, table="far_books")[0])

    seen = {m["ticker"] for m in markets}
    options = []
    for currency in sorted({a["deribit"] for name, a in cfg["assets"].items()
                            if name in seen and "deribit" in a}):
        options += deribit_options(http.get(DERIBIT, venue="deribit", identifier=currency,
                                            params={"currency": currency, "kind": "option"}),
                                   cycle_id)
    hour = now_utc().astimezone(market_tz()).hour
    if is_regular_hours() and hour in cfg["yahoo_hours"]:
        users: dict[str, set[str]] = {}         # symbol -> the assets that need its chain
        for name, a in cfg["assets"].items():
            for symbol in a.get("yahoo", []) if name in seen else []:
                users.setdefault(symbol, set()).add(name)
        for symbol, names in users.items():
            options += yahoo_options(http, symbol, deadline_days(markets, names), cycle_id)
    write_table("far_options", options)
    counts["options"] = len(options)


def main() -> int:
    ensure_dirs()
    started, cycle_id, counts, status = now_utc(), new_cycle_id(), {}, "ok"
    http = Http(deadline=steady_seconds() + MAX_SECONDS)
    http.session.headers["User-Agent"] = "market-data-reader/1.0"
    try:
        collect(http, cycle_id, counts)
    except Exception:
        log.error("far crashed:\n%s", traceback.format_exc())
        status = "error"
    ended = now_utc()
    write_table("far_runs", [{
        "cycle_id": cycle_id, "fetched_at_utc": utc_iso(ended), "job": "far",
        "started_at_utc": utc_iso(started), "ended_at_utc": utc_iso(ended),
        "duration_seconds": (ended - started).total_seconds(), "status": status,
        "counts_json": json.dumps(counts, sort_keys=True), "failure_count": len(http.failures),
        "notes": "; ".join(f"{f['identifier']}: {f['error']}"[:200]
                           for f in http.failures[:5]) or None}])
    log.info("far %s in %.0f s: %s, %d failure(s)", status, (ended - started).total_seconds(),
             counts, len(http.failures))
    return int(status == "error")


if __name__ == "__main__":
    sys.exit(main())

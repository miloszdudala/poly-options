"""Option chains: yfinance from 2026-12-23 (Cboe's delayed quotes until
2026-11-19, Nasdaq's 2026-11-27..12-17).

The source's own IV/greeks are stored verbatim but treated as unverified; we
keep every raw input needed to recompute IV ourselves later.
"""
from __future__ import annotations

import datetime as dt
import re

from config import Underlying, markets_cfg, underlyings_cfg
from levels import StrikeFilter, tracked_deadlines
from storage import raw_enabled, write_raw, write_table
from util import (
    Http, get_logger, market_tz, now_utc, parse_iso, steady_seconds, utc_iso, yf_pause,
)

log = get_logger("options")

# OCC-style contract symbol: ROOT + YYMMDD + C/P + strike * 1000, zero padded.
OCC_RE = re.compile(r"^([A-Z0-9^.]{1,6}?)(\d{6})([CP])(\d{8})$")


def parse_occ(symbol: str) -> dict | None:
    """Split an OCC contract symbol into root, expiry, type and strike."""
    m = OCC_RE.match((symbol or "").strip().upper())
    if not m:
        return None
    root, ymd, cp, strike = m.groups()
    try:
        expiry = dt.datetime.strptime(ymd, "%y%m%d").date()
    except ValueError:
        return None
    return {
        "root": root,
        "expiry": expiry.isoformat(),
        "option_type": "call" if cp == "C" else "put",
        "strike": int(strike) / 1000.0,
    }


def select_expiries(expiries: list[str], today: dt.date | None = None) -> list[str]:
    """All expiries within max_days_out, plus the December expiry nearest year-end."""
    cfg = underlyings_cfg()["options"]
    today = today or now_utc().astimezone(market_tz()).date()
    horizon = today + dt.timedelta(days=cfg["max_days_out"])

    parsed: list[dt.date] = []
    for text in expiries:
        try:
            parsed.append(dt.date.fromisoformat(str(text)[:10]))
        except ValueError:
            continue
    parsed = sorted(set(parsed))

    keep = {d for d in parsed if today <= d <= horizon}

    if cfg.get("include_year_end_december"):
        # Year-end Kalshi markets settle on the last session of the year, so take
        # the December expiry closest to 31 December (this year's, else the next).
        decembers = [d for d in parsed if d.month == 12 and d >= today]
        if decembers:
            year = min(d.year for d in decembers)
            same_year = [d for d in decembers if d.year == year]
            keep.add(min(same_year, key=lambda d: abs((d - dt.date(year, 12, 31)).days)))

    return [d.isoformat() for d in sorted(keep)]


# --------------------------------------------------------------------- Cboe


def cycle_expiries(expiries: list[str], deadlines: set[str],
                   today: dt.date | None = None) -> list[str]:
    """The first expiry at or after each deadline that has not passed: all the
    every-cycle pass asks for, one request each."""
    today = today or now_utc().astimezone(market_tz()).date()
    listed = sorted({str(text)[:10] for text in expiries})
    picked = {next((e for e in listed if e >= day), None)
              for day in deadlines if day >= today.isoformat()}
    return sorted(picked - {None})


def fetch_cboe(http: Http, und: Underlying, cycle_id: str,
               strikes: "StrikeFilter | None" = None) -> tuple[list[dict], list[dict]]:
    """Cboe delayed quotes. Returns (option rows, underlying quote rows).

    Indices take a leading underscore (_SPX); the plain symbol returns 403.
    """
    cfg = markets_cfg()["cboe"]
    url = f"{cfg['base']}/{und.cboe_symbol}.json"
    payload = http.get(url, venue="cboe", identifier=und.symbol)
    if not payload:
        return [], []

    if raw_enabled("option_chains"):
        write_raw("cboe", und.symbol, payload, cycle_id)
    fetched_at = utc_iso()
    data = payload.get("data") or {}
    # The two naive timestamps in this payload are in DIFFERENT zones, verified
    # against the wall clock 2026-09-17: the top-level `timestamp` is UTC (it
    # read 02:39:22 when UTC was 02:39:46), while per-contract `last_trade_time`
    # is US Eastern (15:55:00, the last print before the 16:00 ET close).
    # Assuming Eastern for both pushed source_quote_time_utc four hours into the
    # future - i.e. later than our own fetch time - which silently breaks any
    # staleness check or delta-adjustment that leans on it.
    src_ts = parse_iso(payload.get("timestamp"))
    src_iso = src_ts.isoformat() if src_ts else None

    wanted = set(select_expiries([
        (parse_occ(o.get("option", "")) or {}).get("expiry")
        for o in data.get("options") or []
        if parse_occ(o.get("option", ""))
    ]))

    spot_price = data.get("current_price")
    rows = []
    for o in data.get("options") or []:
        occ = parse_occ(o.get("option", ""))
        if not occ or occ["expiry"] not in wanted:
            continue
        if strikes and not strikes.accepts(und.symbol, occ["strike"], spot_price):
            continue
        last_trade = parse_iso(o.get("last_trade_time"), assume_tz=market_tz())
        rows.append({
            "cycle_id": cycle_id,
            "fetched_at_utc": fetched_at,
            "source": "cboe",
            "symbol": und.symbol,
            "underlying": und.symbol,
            "contract_symbol": o.get("option"),
            "option_type": occ["option_type"],
            "expiry": occ["expiry"],
            "strike": occ["strike"],
            "bid": o.get("bid"),
            "ask": o.get("ask"),
            "bid_size": o.get("bid_size"),
            "ask_size": o.get("ask_size"),
            "last_price": o.get("last_trade_price"),
            "last_trade_time_utc": last_trade.isoformat() if last_trade else None,
            "volume": o.get("volume"),
            "open_interest": o.get("open_interest"),
            "source_iv": o.get("iv"),
            "source_delta": o.get("delta"),
            "source_gamma": o.get("gamma"),
            "source_theta": o.get("theta"),
            "source_vega": o.get("vega"),
            "source_rho": o.get("rho"),
            "source_theo": o.get("theo"),
            "source_quote_time_utc": src_iso,
            "open": o.get("open"),
            "high": o.get("high"),
            "low": o.get("low"),
            "prev_day_close": o.get("prev_day_close"),
            "in_the_money": None,
        })

    spot = [{
        "cycle_id": cycle_id,
        "fetched_at_utc": fetched_at,
        "source": "cboe",
        "symbol": und.symbol,
        "last_price": data.get("current_price"),
        "bid": data.get("bid"),
        "ask": data.get("ask"),
        "bid_size": data.get("bid_size"),
        "ask_size": data.get("ask_size"),
        "open": data.get("open"),
        "high": data.get("high"),
        "low": data.get("low"),
        "prev_close": data.get("prev_day_close"),
        "volume": data.get("volume"),
        "iv30": data.get("iv30"),
        "source_quote_time_utc": src_iso,
    }] if data else []

    return rows, spot


# ------------------------------------------------------------------- Nasdaq


def _num(text) -> float | None:
    """Nasdaq prints every number as text: '1,234.50', '$355.58', '--' for none."""
    try:
        return float(str(text).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def fetch_nasdaq(http: Http, und: Underlying, cycle_id: str,
                 strikes: "StrikeFilter | None" = None) -> tuple[list[dict], list[dict]]:
    """Nasdaq's delayed composite (OPRA) chain, written as Cboe's rows were.

    The replacement for Cboe from 2026-11-27 (cdn.cboe.com went behind
    Cloudflare on 2026-11-20). One row of the payload is one strike of one
    expiry with the call and the put side by side; the contract's OCC symbol is
    the tail of its `drillDownURL` ('aapl--261127c00110000').

    What Nasdaq does not publish stays None: quote sizes, IV and greeks (the
    model inverts the mid itself), the day's open/high/low, and above all any
    time: no per-contract trade time and no quote time. `model/store.py`
    therefore takes the quote time as the fetch time less the feed's delay.
    """
    if not und.nasdaq_class:
        return [], []
    cfg = markets_cfg()["nasdaq"]
    today = now_utc().astimezone(market_tz()).date()
    horizon = today + dt.timedelta(days=underlyings_cfg()["options"]["max_days_out"])
    # Far enough for the year-end December expiry; select_expiries trims the rest.
    until = max(horizon, dt.date(today.year, 12, 31))
    payload = http.get(
        f"{cfg['base']}/{und.symbol}/option-chain", venue="nasdaq", identifier=und.symbol,
        params={"assetclass": und.nasdaq_class, "limit": cfg["limit"],
                "fromdate": today.isoformat(), "todate": until.isoformat(),
                "excode": "oprac", "callput": "callput", "money": "all", "type": "all"})
    data = (payload or {}).get("data") or {}
    table = (data.get("table") or {}).get("rows") or []
    if not table:
        if payload:
            http.failures.append({"venue": "nasdaq", "identifier": und.symbol, "url": "",
                                  "error": f"empty chain: {payload.get('status')}",
                                  "failed_at_utc": utc_iso()})
        return [], []

    if raw_enabled("option_chains"):
        write_raw("nasdaq", und.symbol, payload, cycle_id)
    fetched_at = utc_iso()
    # 'LAST TRADE: $355.58 (AS OF NOV 25, 2026)' / 'LATEST INDEX VALUE: 26,046.90 (...)'
    found = re.search(r":\s*\$?([\d,]+\.?\d*)", data.get("lastTrade") or "")
    spot_price = _num(found.group(1)) if found else None

    contracts = []
    for row in table:
        occ = parse_occ((row.get("drillDownURL") or "").rsplit("/", 1)[-1].replace("-", ""))
        if occ:
            contracts.append((row, occ))
    wanted = set(select_expiries([occ["expiry"] for _, occ in contracts]))

    rows = []
    for row, occ in contracts:
        if occ["expiry"] not in wanted:
            continue
        if strikes and not strikes.accepts(und.symbol, occ["strike"], spot_price):
            continue
        ymd = occ["expiry"][2:].replace("-", "")
        strike = f"{round(occ['strike'] * 1000):08d}"
        for kind, side in (("call", "c"), ("put", "p")):
            rows.append({
                "cycle_id": cycle_id,
                "fetched_at_utc": fetched_at,
                "source": "nasdaq",
                "symbol": und.symbol,
                "underlying": und.symbol,
                "contract_symbol": f"{occ['root']}{ymd}{kind[0].upper()}{strike}",
                "option_type": kind,
                "expiry": occ["expiry"],
                "strike": occ["strike"],
                "bid": _num(row.get(f"{side}_Bid")),
                "ask": _num(row.get(f"{side}_Ask")),
                "bid_size": None, "ask_size": None,
                "last_price": _num(row.get(f"{side}_Last")),
                "last_trade_time_utc": None,
                "volume": _num(row.get(f"{side}_Volume")),
                "open_interest": _num(row.get(f"{side}_Openinterest")),
                "source_iv": None, "source_delta": None, "source_gamma": None,
                "source_theta": None, "source_vega": None, "source_rho": None,
                "source_theo": None,
                "source_quote_time_utc": None,
                "open": None, "high": None, "low": None,
                "prev_day_close": None,
                "in_the_money": None,
            })

    spot = [{
        "cycle_id": cycle_id, "fetched_at_utc": fetched_at,
        "source": "nasdaq", "symbol": und.symbol, "last_price": spot_price,
        "bid": None, "ask": None, "bid_size": None, "ask_size": None,
        "open": None, "high": None, "low": None, "prev_close": None,
        "volume": None, "iv30": None, "source_quote_time_utc": None,
    }]
    return rows, spot


# ----------------------------------------------------------------- yfinance


def fetch_yfinance(und: Underlying, cycle_id: str, failures: list,
                   strikes: "StrikeFilter | None" = None, spot: float | None = None,
                   deadlines: set[str] | None = None) -> tuple[list[dict], list[dict]]:
    """yfinance chain + spot. Never raises: one bad ticker must not stop the run.

    With `deadlines` (the every-cycle pass) only the first expiry at or after
    each of those days is asked for, the pause is short, and the stock price is
    the one that comes with the chain. Without (the daily pass) it is every
    expiry in the horizon.
    """
    import yfinance as yf

    every_cycle = deadlines is not None
    if every_cycle and not deadlines:
        return [], []                   # no tracked market needs this chain
    fetched_at = utc_iso()
    rows: list[dict] = []
    spot_rows: list[dict] = []
    try:
        ticker = yf.Ticker(und.yf_symbol)
        listed = list(ticker.options or [])
        expiries = select_expiries(listed)
        if every_cycle:
            expiries = cycle_expiries(expiries, deadlines)
    except Exception as exc:
        failures.append({"venue": "yfinance", "identifier": und.symbol,
                         "url": f"yf:{und.yf_symbol}", "error": f"expiries: {exc}",
                         "failed_at_utc": utc_iso()})
        return [], []

    if not expiries:
        log.info("%s: no yfinance expiries in horizon (no chain?)", und.symbol)

    quote: dict = {}
    for expiry in expiries:
        yf_pause(every_cycle)
        try:
            chain = ticker.option_chain(expiry)
        except Exception as exc:
            failures.append({"venue": "yfinance", "identifier": f"{und.symbol}:{expiry}",
                             "url": f"yf:{und.yf_symbol}", "error": str(exc),
                             "failed_at_utc": utc_iso()})
            continue
        quote = getattr(chain, "underlying", None) or quote
        spot = spot or quote.get("regularMarketPrice")
        for kind, frame in (("call", chain.calls), ("put", chain.puts)):
            for rec in frame.to_dict("records"):
                if strikes and not strikes.accepts(und.symbol, rec.get("strike"), spot):
                    continue
                last_trade = rec.get("lastTradeDate")
                rows.append({
                    "cycle_id": cycle_id,
                    "fetched_at_utc": fetched_at,
                    "source": "yfinance",
                    "symbol": und.symbol,
                    "underlying": und.symbol,
                    "contract_symbol": rec.get("contractSymbol"),
                    "option_type": kind,
                    "expiry": expiry,
                    "strike": rec.get("strike"),
                    "bid": rec.get("bid"),
                    "ask": rec.get("ask"),
                    "bid_size": None,   # yfinance does not expose quote sizes
                    "ask_size": None,
                    "last_price": rec.get("lastPrice"),
                    # yfinance's own per-contract quote timestamp.
                    "last_trade_time_utc": last_trade.isoformat() if last_trade is not None and str(last_trade) != "NaT" else None,
                    # Of the contract's last trading day, not of today: the
                    # reader (model/store.py) counts it only if that day is today.
                    "volume": rec.get("volume"),
                    "open_interest": rec.get("openInterest"),
                    "source_iv": rec.get("impliedVolatility"),
                    "source_delta": None, "source_gamma": None, "source_theta": None,
                    "source_vega": None, "source_rho": None, "source_theo": None,
                    "source_quote_time_utc": None,
                    "open": None, "high": None, "low": None,
                    "prev_day_close": None,
                    "in_the_money": rec.get("inTheMoney"),
                })

    if every_cycle:
        if quote.get("regularMarketPrice"):
            stamp = quote.get("regularMarketTime")
            spot_rows.append({
                "cycle_id": cycle_id, "fetched_at_utc": fetched_at,
                "source": "yfinance", "symbol": und.symbol,
                "last_price": quote.get("regularMarketPrice"),
                "bid": None, "ask": None, "bid_size": None, "ask_size": None,
                "open": quote.get("regularMarketOpen"), "high": quote.get("regularMarketDayHigh"),
                "low": quote.get("regularMarketDayLow"),
                "prev_close": quote.get("regularMarketPreviousClose"),
                "volume": quote.get("regularMarketVolume"), "iv30": None,
                "source_quote_time_utc": utc_iso(dt.datetime.fromtimestamp(stamp, dt.timezone.utc)) if stamp else None,
            })
        return rows, spot_rows

    yf_pause()
    try:
        fast = ticker.fast_info
        spot_rows.append({
            "cycle_id": cycle_id, "fetched_at_utc": fetched_at,
            "source": "yfinance", "symbol": und.symbol,
            "last_price": fast.get("lastPrice") if hasattr(fast, "get") else fast.last_price,
            "bid": None, "ask": None, "bid_size": None, "ask_size": None,
            "open": getattr(fast, "open", None), "high": getattr(fast, "day_high", None),
            "low": getattr(fast, "day_low", None),
            "prev_close": getattr(fast, "previous_close", None),
            "volume": getattr(fast, "last_volume", None), "iv30": None,
            "source_quote_time_utc": None,
        })
    except Exception as exc:
        failures.append({"venue": "yfinance", "identifier": f"{und.symbol}:spot",
                         "url": f"yf:{und.yf_symbol}", "error": str(exc),
                         "failed_at_utc": utc_iso()})

    return rows, spot_rows


def collect_options(http: Http, underlyings: list[Underlying], cycle_id: str,
                    include_yfinance: bool | None = None,
                    max_seconds: float | None = None) -> dict:
    """Collect option chains; failures are isolated per underlying. After
    `max_seconds` no further ticker is asked for: the books wait for this.

    Cboe was the per-cycle source until it was blocked on 2026-11-20: all 25
    tickers in ~29 s, with bid/ask sizes, greeks and per-contract quote times.
    Nasdaq replaced it (bid/ask, volume and open interest only; no SPX) until
    it stopped answering on 2026-12-17. yfinance is the per-cycle source from
    2026-12-23: every expiry is a separate request, so a cycle asks only for
    the expiries tracked markets need, and the daily job (`include_yfinance`)
    for all of them (~406 s).
    """
    feeds = [(name, fetch) for name, fetch in (("cboe", fetch_cboe), ("nasdaq", fetch_nasdaq))
             if markets_cfg()[name].get("enabled", True)]
    deadlines = None
    if include_yfinance is None:
        include_yfinance = underlyings_cfg()["options"].get("yfinance_every_cycle", False)
        deadlines = tracked_deadlines() if include_yfinance else None

    strikes = StrikeFilter()
    opt_rows: list[dict] = []
    spot_rows: list[dict] = []
    per_source = {"cboe": 0, "nasdaq": 0, "yfinance": 0}

    started = steady_seconds()
    for n, und in enumerate(underlyings):
        if max_seconds and steady_seconds() - started > max_seconds:
            log.warning("options: out of time, %d tickers not asked for", len(underlyings) - n)
            break
        spot = None
        for name, fetch in feeds:
            try:
                rows, spot_got = fetch(http, und, cycle_id, strikes)
            except Exception as exc:
                log.exception("%s failed for %s", name, und.symbol)
                http.failures.append({"venue": name, "identifier": und.symbol,
                                      "url": "", "error": str(exc),
                                      "failed_at_utc": utc_iso()})
                rows, spot_got = [], []
            opt_rows += rows
            spot_rows += spot_got
            per_source[name] += len(rows)
            if spot_got:
                spot = spot_got[0].get("last_price")

        # Its calls do not go through `http`, so the run's deadline is checked here.
        if include_yfinance and not (deadlines is not None and http.past_deadline()):
            try:
                rows, spot_got = fetch_yfinance(
                    und, cycle_id, http.failures, strikes, spot,
                    None if deadlines is None else deadlines.get(und.symbol, set()))
            except Exception:
                log.exception("yfinance failed for %s", und.symbol)
                rows, spot_got = [], []
            opt_rows += rows
            spot_rows += spot_got
            per_source["yfinance"] += len(rows)

    log.info("options: cboe=%d nasdaq=%d yfinance=%d | %s", per_source["cboe"],
             per_source["nasdaq"], per_source["yfinance"], strikes.summary())

    if opt_rows:
        write_table("option_quotes", opt_rows)
    if spot_rows:
        write_table("underlying_quotes", spot_rows)
    return {"option_quotes": len(opt_rows), "underlying_quotes": len(spot_rows),
            "strikes_dropped": strikes.dropped, **per_source}

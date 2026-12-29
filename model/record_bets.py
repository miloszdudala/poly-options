"""Add the `live_paper` config's bets (the MVP plus the vol-jump gate from 2026-11-23 and
the worst-quote filter from 2026-12-04) to proof/live_data/BETS.md at the moment they are decided,
and their results to proof/live_data/SETTLEMENTS.md once Polymarket has resolved them.

    .venv/bin/python model/record_bets.py --cycle ID   # that cycle's bets, then results
    .venv/bin/python model/record_bets.py              # results only

Bets: the collector starts it on every session cycle as soon as the books are
stored (`data/src/jobs.py`). The bets it decides on are checked once more just
before they are written (`reread`): their own books and the stock prices are
read again, and a bet is recorded, at the new price, only if it still clears
the bar and its barrier was not touched meanwhile. A cycle with bets adds rows
to the end of the file on `main`, commits and pushes; one without commits
nothing. A cycle that cannot be priced at once is skipped, never recorded late.
Launchd runs it every five minutes for the results.

Settlements: every bet in BETS.md without a settlement is looked up on
Polymarket's public API, and its resolution, not our own reading of the stock's
price, is what gets written. This needs nothing but the two files and the API.

A book that is replaced (the model changed) moves to archive/ and
is listed in ARCHIVED: it takes no new bets, but its open bets are still
settled and its weeks still added to its own PERFORMANCE.md.

proof/ outlives everything else in this repo. Its files depend on nothing else.
Replace this script freely when the code is rebuilt, as long as rows are only
ever added to them.

The commit goes straight onto `main` without touching the checkout, so the
record keeps going whatever branch is checked out.

The pricing is the replay's, with one difference the session forces: the
collector fetches 5-minute bars after the close, so this fetches the last days'
bars itself, in memory. Without them recent touches are invisible. A ticker whose
bars have not reached the cycle is left out of it. Nothing is written to the
stores, so simulation results cannot move.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pandas as pd
import requests

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.append(str(REPO / "data" / "src"))   # see store.py

import store  # noqa: E402
import pipeline  # noqa: E402,F401  (registers the step variants)
import replay  # noqa: E402
from config import markets_cfg, underlyings  # noqa: E402
from live import fetch_live  # noqa: E402
from poly_books import _levels  # noqa: E402
from pipeline import config as configs, markets as markets_step  # noqa: E402
from pipeline.core import Cycle, NotReady, price  # noqa: E402
from pipeline.inputs import BARS_LAG  # noqa: E402
from pipeline.offers import Bar, make_offers  # noqa: E402
from pipeline.sizing import Book  # noqa: E402
from util import Http, chunked, is_resolved, steady_seconds, utc_iso  # noqa: E402

sys.dont_write_bytecode, _bytecode = True, sys.dont_write_bytecode   # keep proof/ to its files
sys.path.insert(0, str(REPO / "proof"))
import performance  # noqa: E402
sys.path.pop(0)
sys.dont_write_bytecode = _bytecode

CONFIG = "live_paper"
BETS = "proof/live_data/BETS.md"
SETTLEMENTS = "proof/live_data/SETTLEMENTS.md"
PERFORMANCE = "proof/live_data/PERFORMANCE.md"
# Earlier books: no new bets, but their open bets are still settled and their
# weeks still added to their own PERFORMANCE.md.
ARCHIVED = ["archive/2026-11-06_max_size"]
BOOKS = [(BETS, SETTLEMENTS, PERFORMANCE)] + [
    (f"{d}/BETS.md", f"{d}/SETTLEMENTS.md", f"{d}/PERFORMANCE.md") for d in ARCHIVED]
LOCK = HERE / "store" / "record_bets.lock"             # one recorder at a time; not in git
# A path here sends new bets to that file (same table, outside the repo,
# nothing committed) instead of proof/, while a changed input is checked;
# settlements are recorded as before. None records to proof/. Used for the
# Nasdaq chain 2026-11-27..12-02 and for the yfinance chain from 2026-12-23.
VALIDATION: Path | None = (Path.home() / "poly-options-results"
                           / "2026-12-23_yahoo_validation" / "BETS.md")
# Only cycles before this day (UTC) go to VALIDATION; from it on, to proof/.
# Decided 2026-12-23: no bets in proof/ for the rest of that week.
VALIDATION_UNTIL = "20261228"
# The fair is as old as the cycle's books: a second read later than this is not
# compared with it (the laptop slept, the network hung) and nothing is recorded.
MAX_REREAD_AGE = pd.Timedelta(minutes=2)
REREAD_SECONDS = 15                                    # budget for the second read
PUSH_SECONDS = 30                                      # a hung push would hold LOCK for good
MARKET_ID_COLUMN = 3
SETTLED_ID_COLUMN = 2
GAMMA_BATCH = 100


# ------------------------------------------------------------------ the table


def table_row(p: replay.Position, written_at: str, code: str, question: str) -> str:
    cells = [_stamp(written_at), _stamp(p.entry_at), _stamp(p.deadline), p.market_id,
             question.replace("|", "/"), p.side, f"{p.shares:.2f}",
             f"{sum(f.price * f.shares for f in p.fills) / p.shares:.3f}", f"{p.cost_usd:.2f}",
             f"{p.win_prob:.1%}", f"{p.ev_usd:.2f}", code]
    return "| " + " | ".join(cells) + " |\n"


def _stamp(when) -> str:
    return pd.Timestamp(when).tz_convert("UTC").strftime("%Y-%m-%d %H:%M:%S")


def table_rows(text: str) -> list[list[str]]:
    """The cells of a table's rows; every row starts with its 20xx write time."""
    return [[cell.strip() for cell in line.split("|")[1:-1]]
            for line in text.splitlines() if line.startswith("| 20")]


def market_ids(text: str, column: int = MARKET_ID_COLUMN) -> set[str]:
    """The markets a table already has a row for."""
    return {row[column] for row in table_rows(text)}


# ------------------------------------------------------------------------ git


def git(repo: Path, *args: str, stdin: str | None = None, env: dict | None = None,
        timeout: float | None = None) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, input=stdin, env={**os.environ, **(env or {})},
                          timeout=timeout)
    return done.stdout.strip()


def read_main(repo: Path, path: str = BETS) -> str:
    return subprocess.run(["git", "-C", str(repo), "show", f"main:{path}"], check=True,
                          capture_output=True, text=True).stdout


def on_main(repo: Path, path: str) -> bool:
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"main:{path}"],
                          capture_output=True).returncode == 0


def append_to_main(repo: Path, rows: str, message: str, path: str = BETS) -> None:
    """Commit `rows` at the end of a table on `main`, whatever is checked out;
    a file `main` does not have yet starts with them."""
    parent = git(repo, "rev-parse", "main")
    old = read_main(repo, path) if on_main(repo, path) else ""
    blob = git(repo, "hash-object", "-w", "--stdin", stdin=old + rows)
    with tempfile.TemporaryDirectory() as folder:
        index = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
        git(repo, "read-tree", "main", env=index)
        git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=index)
        tree = git(repo, "write-tree", env=index)
    commit = git(repo, "commit-tree", tree, "-p", parent, "-m", message)
    git(repo, "update-ref", "refs/heads/main", commit, parent)
    if git(repo, "branch", "--show-current") == "main":
        git(repo, "reset", "-q", "--", path)
        git(repo, "checkout", "--", path)


def push(repo: Path) -> None:
    """Send `main` to GitHub if it is ahead. A failure waits for the next run,
    and the late push time is what a reader then sees."""
    if git(repo, "rev-list", "--count", "origin/main..main") == "0":
        return
    try:
        git(repo, "push", "-q", "origin", "main", timeout=PUSH_SECONDS)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"  push failed, will retry: {exc.stderr or exc}", file=sys.stderr)


# ------------------------------------------------------------------ live bars


def fetch_recent_bars(symbols: dict[str, str]) -> pd.DataFrame:
    """The last five sessions' 5-minute bars from the collector's source, in the
    store's shape. Not only today's: a session's bars reach the store with that
    evening's daily job, and when the laptop slept through it (21 December's
    came after the session of the 22nd) a touch of the day before is invisible."""
    import yfinance as yf

    frames = []
    for symbol, yf_symbol in symbols.items():
        try:
            bars = yf.Ticker(yf_symbol).history(period="5d", interval="5m", auto_adjust=False)
        except Exception as exc:     # one bad ticker must not lose the other bets
            print(f"  bars failed for {symbol}: {exc}", file=sys.stderr)
            continue
        if bars.empty:
            continue
        frames.append(pd.DataFrame({
            "symbol": symbol, "bar_time": bars.index.tz_convert("UTC"),
            "open": bars["Open"].values, "high": bars["High"].values,
            "low": bars["Low"].values, "close": bars["Close"].values}))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def bars_with_recent(stored: pd.DataFrame, recent: pd.DataFrame) -> pd.DataFrame:
    """The stored bars plus the recent ones, the fresh fetch winning any overlap."""
    if recent.empty:
        return stored
    both = pd.concat([stored, recent], ignore_index=True)
    return (both.drop_duplicates(subset=["symbol", "bar_time"], keep="last")
                .sort_values(["bar_time", "symbol"], kind="stable")
                .reset_index(drop=True))


def tickers_behind(recent: pd.DataFrame, symbols: list[str], stamp: pd.Timestamp) -> list[str]:
    """The tickers whose bars have not reached this cycle."""
    newest = recent.groupby("symbol")["bar_time"].max() if len(recent) else pd.Series(dtype=object)
    return [s for s in symbols if s not in newest.index or newest[s] < stamp - BARS_LAG]


# ------------------------------------------------------------------ the model


def reread(cycle: Cycle, wanted: pd.DataFrame) -> tuple[pd.DataFrame, set[str], pd.Timestamp]:
    """The `wanted` markets' books and stock prices, read again now: their asks,
    the markets whose barrier is still untouched, and the time of the read.
    A market whose book or price does not come back is simply not in them."""
    http = Http(deadline=steady_seconds() + REREAD_SECONDS)
    live = {row["symbol"]: row for row in fetch_live(http, cycle.id)}
    untouched = {m.market_id for m in wanted.itertuples()
                 if m.ticker in live and not touched_since(m, live[m.ticker])}
    books = cycle.books
    tokens = (books[books["market_id"].astype(str).isin(untouched)]
              [["token_id", "market_id", "outcome_index"]].drop_duplicates("token_id"))
    meta = {str(t.token_id): {"market_id": str(t.market_id), "outcome_index": t.outcome_index}
            for t in tokens.itertuples()}
    cfg, rows = markets_cfg()["polymarket"], []
    for batch in chunked(list(meta), cfg["books_batch_size"]):
        answer = http.post(f"{cfg['clob_base']}/books", venue="polymarket", identifier="reread",
                           json=[{"token_id": t} for t in batch])
        for book in answer or []:
            token = str(book.get("asset_id"))
            if token in meta:
                rows += _levels(book, meta[token], cycle.id, utc_iso())
    asks = pd.DataFrame([r for r in rows if r["side"] == "ask"])
    return asks, untouched, pd.Timestamp.now(tz="UTC")


def touched_since(market, live: dict) -> bool:
    """Whether the live price is beyond the barrier, or the day's high / low
    reached it after the cycle read them."""
    up = market.contract_type == "hit_up"
    sign = 1 if up else -1
    level = sign * market.level
    extreme = live["high" if up else "low"]          # `before` is missing without a first live read
    before = getattr(market, "day_high" if up else "day_low", float("nan"))
    return bool(sign * live["last_price"] >= level
                or (extreme is not None and sign * extreme >= level
                    and not sign * before >= level))


def decide(cycle_id: str, config: dict, held: set[str],
           second_read=None) -> tuple[list[replay.Position], pd.Timestamp]:
    """One cycle through the replay's own steps: the new bets, and their clock.
    With `second_read` (`reread`), only the bets that clear the bar again on it,
    at its prices; the fair stays the cycle's."""
    fee = replay._build("fee", config)
    model = replay._build("sizing", config)
    fills = dict(config["fills"])
    bar = Bar(**config["bar"])
    types = markets_step.contract_types(config["markets"])
    cycle = Cycle(cycle_id, types, replay._build("venue", config))
    now = cycle.now
    priced = price(cycle, config)

    def buy(markets, asks, when, only=None) -> dict:
        account = replay._build("account", config)
        offers, behind = make_offers(markets, asks, fee, bar, fills, held, when)
        offers = [o for o in offers if only is None or (o.market_id, o.side) in only]
        bought, taken = {}, set(held)
        for order in model.decide(offers, Book(cash=account.cash())) or []:
            replay._fill(order, behind, bought, taken, account, fee, fills, cycle_id, when)
        return bought

    bought = buy(priced, cycle.asks, now)
    if second_read and bought:
        wanted = priced[priced["market_id"].isin({market_id for market_id, _ in bought})]
        asks, untouched, when = second_read(cycle, wanted)
        if when - now > MAX_REREAD_AGE:
            raise NotReady(f"{cycle_id}: second read {(when - now).total_seconds():.0f} s "
                           "after the first, nothing recorded")
        again = buy(wanted[wanted["market_id"].isin(untouched)], asks, when, only=set(bought))
        print(f"  {cycle_id}: {len(again)} of {len(bought)} bet(s) still clear the bar "
              f"{(when - now).total_seconds():.0f} s later")
        bought, now = again, when
    return list(bought.values()), now


def questions_for(ids: list[str]) -> dict[str, str]:
    """Each market's own wording, so a reader can find it on Polymarket."""
    quoted = ", ".join(f"'{m}'" for m in ids)
    frame = store._q(f"select distinct market_id, question from {store._src('poly_markets')} "
                     f"where market_id in ({quoted})")
    return dict(zip(frame["market_id"].astype(str), frame["question"]))


def record_cycle(cycle_id: str) -> None:
    """Price one cycle, check its bets on a second read and append them."""
    config = configs.load(CONFIG)
    excluded = set(config["markets"].get("exclude_tickers") or [])
    symbols = {u.symbol: u.yf_symbol for u in underlyings() if u.symbol not in excluded}
    recent = fetch_recent_bars(symbols)
    stale = tickers_behind(recent, list(symbols), pd.Timestamp(store.cycle_start(cycle_id)))
    config["markets"]["exclude_tickers"] = sorted(excluded | set(stale))
    stored = store.bars_5m()
    store.bars_5m = lambda: bars_with_recent(stored, recent)   # this process only

    try:
        trial_file = VALIDATION if VALIDATION and cycle_id[:8] < VALIDATION_UNTIL else None
        trial = trial_file.read_text() if trial_file and trial_file.exists() else ""
        bets, _ = decide(cycle_id, config, market_ids(read_main(REPO)) | market_ids(trial),
                         second_read=reread)
    except NotReady as exc:         # e.g. SPY's bars are behind: the next cycle is minutes away
        print(f"  {exc}", file=sys.stderr)
        return

    if bets:
        written_at = pd.Timestamp.now(tz="UTC")
        code = git(REPO, "describe", "--always", "--dirty")
        questions = questions_for([p.market_id for p in bets])
        rows = "".join(table_row(p, written_at, code, questions.get(p.market_id, ""))
                       for p in bets)
        if trial_file:
            trial_file.parent.mkdir(parents=True, exist_ok=True)
            head = "" if trial else "".join(read_main(REPO).splitlines(keepends=True)[:2])
            with trial_file.open("a") as out:
                out.write(head + rows)
        else:
            append_to_main(REPO, rows, f"{len(bets)} bet(s) from cycle {cycle_id}")
    left_out = f", left out {' '.join(stale)}" if stale else ""
    print(f"{cycle_id}: {len(bets)} bet(s){' (validation file)' if trial_file else ''}{left_out}")
    push(REPO)


# ---------------------------------------------------------------- settlements


def unsettled(bets: str, settlements: str) -> list[list[str]]:
    """The rows of BETS.md with no row yet in SETTLEMENTS.md."""
    done = market_ids(settlements, SETTLED_ID_COLUMN)
    return [row for row in table_rows(bets) if row[MARKET_ID_COLUMN] not in done]


def closed_markets(ids: list[str]) -> dict[str, dict]:
    """Polymarket's public record of those markets that have closed."""
    url = markets_cfg()["polymarket"]["gamma_base"] + "/markets"
    found = {}
    for start in range(0, len(ids), GAMMA_BATCH):
        batch = ids[start:start + GAMMA_BATCH]
        answer = requests.get(url, params={"id": batch, "closed": "true", "limit": GAMMA_BATCH},
                              timeout=30)
        answer.raise_for_status()
        found.update({str(m["id"]): m for m in answer.json()})
    return found


def settlement_row(bet: list[str], market: dict, written_at) -> str | None:
    """A row for a resolved market; None while it is unresolved or in dispute.
    Only what BETS.md does not already say, joined on the market ID. Outcome 0
    is what a YES buys and outcome 1 what a NO buys."""
    if not is_resolved(market):
        return None
    prices = [float(x) for x in json.loads(market["outcomePrices"])]
    if sorted(prices) not in ([0.0, 1.0], [0.5, 0.5]):
        return None
    outcomes = json.loads(market["outcomes"])
    won = outcomes[prices.index(1.0)] if 1.0 in prices else "50-50"
    side, shares, cost = bet[5], float(bet[6]), float(bet[8])
    payout = prices[0 if side == "YES" else 1] * shares
    cells = [_stamp(written_at), _stamp(market["closedTime"]), bet[MARKET_ID_COLUMN], won,
             f"{payout:.2f}", f"{payout - cost:.2f}"]
    return "| " + " | ".join(cells) + " |\n"


def record_settlements() -> int:
    for bets, settlements, performance_path in BOOKS:
        if on_main(REPO, bets):
            settle_book(bets, settlements)
            record_performance(bets, settlements, performance_path)
    push(REPO)
    return 0


def settle_book(bets: str, settlements: str) -> None:
    waiting = unsettled(read_main(REPO, bets), read_main(REPO, settlements))
    if waiting:
        closed = closed_markets([row[MARKET_ID_COLUMN] for row in waiting])
        written_at = pd.Timestamp.now(tz="UTC")
        rows = [settlement_row(row, closed[row[MARKET_ID_COLUMN]], written_at)
                for row in waiting if row[MARKET_ID_COLUMN] in closed]
        rows = [row for row in rows if row]
        if rows:
            append_to_main(REPO, "".join(rows), f"{len(rows)} settlement(s)", settlements)
            print(f"{len(rows)} settlement(s) in {settlements}")


def record_performance(bets: str = BETS, settlements: str = SETTLEMENTS,
                       path: str = PERFORMANCE) -> None:
    """Bring a book's PERFORMANCE.md on `main` up to date with its BETS.md and
    SETTLEMENTS.md. The table only ever grows; one that would change an
    existing row is not written."""
    new = performance.table(read_main(REPO, bets), read_main(REPO, settlements),
                            pd.Timestamp.now(tz="UTC").to_pydatetime())
    old = read_main(REPO, path) if on_main(REPO, path) else ""
    if new == old:
        return
    if not new.startswith(old):
        print(f"  {path} would change an existing row; left alone", file=sys.stderr)
        return
    weeks = len(performance.rows(new)) - len(performance.rows(old))
    append_to_main(REPO, new[len(old):], f"{weeks} week(s) of performance", path)
    print(f"{weeks} week(s) of performance")


def main() -> int:
    parser = argparse.ArgumentParser(description="record bets and their results in proof/")
    parser.add_argument("--cycle", help="the cycle whose bets to record; none: results only")
    args = parser.parse_args()
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)     # both write to `main`; released on exit
        try:
            if args.cycle:
                record_cycle(args.cycle)
        finally:             # a failed bet cycle must not hold up the results
            record_settlements()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

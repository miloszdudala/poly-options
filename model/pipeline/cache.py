"""The pricing steps' output, kept on disk per cycle so a replay does not
reprice what it priced before.

Keyed by everything that could change the answer: the pricing steps'
settings in the config, the source code of the pricing modules, and the store
being read. Change any of them - a vol variant, a gate parameter, a line in
`prob.py`, a sample instead of the full store - and the key changes, so a
stale price can never be read back. Files live in
`model/store/cache/<key>/<date>/<cycle>.parquet`, beside a copy of the
settings that made them.

`fill` prices the days a run needs side by side before it starts.
"""
from __future__ import annotations

import hashlib
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd
import yaml

import store
from pipeline import config as configs, markets as markets_step
from pipeline.core import PRICING_STEPS, Cycle, NotReady, get, price

ROOT = Path(__file__).resolve().parent.parent / "store" / "cache"
SOURCES = ("core.py", "venues.py", "markets.py", "inputs.py", "vol.py", "prob.py", "gates.py",
           "maths.py", "wti.py",
           "../store.py", "../sessions.py")


def key(config: dict) -> str:
    here = Path(__file__).resolve().parent
    code = hashlib.sha1(b"".join((here / s).read_bytes() for s in SOURCES)).hexdigest()
    return hashlib.sha1(f"{configs.digest(config, ('venue',) + PRICING_STEPS)}|{code}|{store.ROOT}"
                        .encode()).hexdigest()[:12]


def _path(folder: Path, cycle_id: str) -> Path:
    return folder / store.cycle_date(cycle_id) / f"{cycle_id}.parquet"


def _keep(frame: pd.DataFrame, folder: Path, cycle_id: str, config: dict) -> None:
    path = _path(folder, cycle_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    settings = folder / "config.yaml"
    if not settings.exists():
        settings.write_text(yaml.safe_dump({s: config[s] for s in ("venue",) + PRICING_STEPS}
                                           | {"store": str(store.ROOT)}, sort_keys=False))
    # A run stopped half way leaves no broken price, and two runs at once share no file.
    part = path.with_suffix(f".{os.getpid()}.part")
    frame.to_parquet(part, index=False)
    part.replace(path)


def priced(cycle: Cycle, config: dict, use_cache: bool = True) -> pd.DataFrame:
    """The cycle's priced markets: from the cache if there, else priced now
    and kept. Raises `core.NotReady` (and caches nothing) when the cycle cannot
    be priced yet."""
    if not use_cache:
        return price(cycle, config)
    folder = ROOT / key(config)
    path = _path(folder, cycle.id)
    if path.exists():
        return pd.read_parquet(path)
    frame = price(cycle, config)
    _keep(frame, folder, cycle.id, config)
    return frame


def fill(dates: list[str], config: dict, workers: int = 4, at_least: int = 40) -> None:
    """Price what the cache lacks of `dates`, `workers` days at a time.

    A cycle's prices need no other cycle, only the decisions have to be taken in
    order, so the run that follows gives the same result. Fewer than `at_least`
    cycles are left to that run: starting the processes would take longer.
    """
    params = dict(config["venue"])
    venue = get("venue", params.pop("use"))(**params)
    folder = ROOT / key(config)
    days: dict[str, list[str]] = {}
    for cycle_id in venue.cycles(dates):
        if not _path(folder, cycle_id).exists():
            days.setdefault(store.cycle_date(cycle_id), []).append(cycle_id)
    if sum(len(cycles) for cycles in days.values()) < at_least:
        return
    jobs = [(cycles, config, venue, str(store.ROOT)) for cycles in days.values()]
    with ProcessPoolExecutor(workers, multiprocessing.get_context("spawn"), os.nice, (10,)) as pool:
        for frames in pool.map(_price_day, jobs):
            for cycle_id, frame in frames:
                _keep(frame, folder, cycle_id, config)


def _price_day(job) -> list[tuple[str, pd.DataFrame]]:
    cycles, config, venue, root = job
    if str(store.ROOT) != root:
        store.use(root)
    types = markets_step.contract_types(config["markets"])
    out = []
    for cycle_id in cycles:
        try:
            out.append((cycle_id, price(Cycle(cycle_id, types, venue), config)))
        except NotReady:
            continue
    return out

"""A run can be killed at any moment and the bet recorder reads while the
collector writes: a file in the store is either whole or not there."""
import json

import pytest

import storage


@pytest.fixture
def store_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "META_DIR", tmp_path / "meta")
    monkeypatch.setattr(storage, "PARQUET_DIR", tmp_path / "parquet")
    return tmp_path


def _files(root):
    return sorted(p.name for p in root.rglob("*") if p.is_file())


def test_metadata_survives_a_run_killed_while_rewriting_it(store_dir, monkeypatch):
    storage.write_meta("poly_markets_latest", {"markets": [1, 2, 3]})

    def dies_halfway(payload, fh, **_):
        fh.write('{"markets": [1, 2')
        raise KeyboardInterrupt

    monkeypatch.setattr(storage.json, "dump", dies_halfway)
    with pytest.raises(KeyboardInterrupt):
        storage.write_meta("poly_markets_latest", {"markets": []})
    assert storage.read_meta("poly_markets_latest") == {"markets": [1, 2, 3]}
    assert _files(store_dir) == ["poly_markets_latest.json"]


def test_a_table_part_appears_only_when_it_is_complete(store_dir, monkeypatch):
    seen = []
    real = storage.pq.write_table

    def watched(arrow, where, **kw):
        real(arrow, where, **kw)
        seen.extend(store_dir.rglob("*.parquet"))      # what a reader's glob would find now

    monkeypatch.setattr(storage.pq, "write_table", watched)
    path = storage.write_table("runs", [{"cycle_id": "20261229T143004Z-abc123", "status": "ok"}])
    assert seen == []
    assert path.parent.name == "date=2026-12-29"
    assert storage.pq.read_table(path).num_rows == 1
    assert _files(store_dir) == [path.name]


def test_a_table_part_that_failed_leaves_nothing_behind(store_dir, monkeypatch):
    def dies_halfway(arrow, where, **_):
        where.write_bytes(b"PAR1 and no footer")
        raise OSError("disk full")

    monkeypatch.setattr(storage.pq, "write_table", dies_halfway)
    with pytest.raises(OSError):
        storage.write_table("runs", [{"cycle_id": "20261229T143004Z-abc123", "status": "ok"}])
    assert _files(store_dir) == []


def test_metadata_round_trips(store_dir):
    payload = {"b": [1, {"c": None}], "a": "ż"}
    path = storage.write_meta("x/y z", payload)
    assert json.loads(path.read_text()) == payload
    assert storage.read_meta("x/y z") == payload
    assert storage.read_meta("never written") is None

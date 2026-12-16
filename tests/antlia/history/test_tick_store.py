"""Tick tables in the store: a write restates a write (C10), and a write streams (C5)."""

from __future__ import annotations

import dataclasses
import datetime as dt

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from antlia.history import store
from antlia.history.types import DATED, PROVENANCE
from antlia.schema import Asset, Column, Dataset

UTC = dt.UTC
T0 = dt.datetime(2026, 1, 5, 15, 0, tzinfo=UTC)

#: A tick table in miniature: its key is not unique, and a write is a whole
#: (symbol, day, scope).
TICK = Dataset(
    name="tick_fixture",
    asset=Asset.EQ,
    key=("date", "symbol", "ts"),
    columns=(
        Column("date", "DATE"),
        Column("symbol", "VARCHAR"),
        Column("ts", "TIMESTAMP WITH TIME ZONE"),
        Column("scope", "VARCHAR"),
        Column("price", "DOUBLE"),
    ),
    provenance=PROVENANCE,
    restate="write",
    restate_by=("scope",),
)

PROJECTION = {
    "date": 'CAST("day" AS DATE)',
    "symbol": '"symbol"',
    "ts": '"t"',
    "scope": '"scope"',
    "price": '"px"',
}

RAW = pa.schema(
    [
        ("day", pa.string()),
        ("symbol", pa.string()),
        ("t", pa.timestamp("us", tz="UTC")),
        ("scope", pa.string()),
        ("px", pa.float64()),
    ]
)


@pytest.fixture(autouse=True)
def dated(monkeypatch):
    monkeypatch.setattr(store, "DATED", DATED | {TICK.name})


def rows(*items, day="2026-01-05", symbol="XYZ", scope="u1"):
    """`items` are (seconds after T0, price)."""
    return pa.Table.from_pylist(
        [
            {
                "day": day,
                "symbol": symbol,
                "t": T0 + dt.timedelta(seconds=s),
                "scope": scope,
                "px": p,
            }
            for s, p in items
        ],
        schema=RAW,
    )


def write(base, frame, at, spec=TICK):
    return store.write(base, "fake", spec, frame, PROJECTION["date"], ingested_at=at)


def read(base, spec=TICK, **kw):
    return store.read(base, "fake", spec, PROJECTION, **kw)


def prices(table):
    return sorted(table.column("price").to_pylist())


AT1 = dt.datetime(2026, 1, 6, 1, tzinfo=UTC)
AT2 = dt.datetime(2026, 1, 7, 1, tzinfo=UTC)


def test_ties_on_the_key_all_survive_a_default_read(tmp_path):
    write(tmp_path, rows((0, 1.0), (0, 1.1), (0, 1.2)), AT1)
    assert prices(read(tmp_path)) == [1.0, 1.1, 1.2]


def test_per_row_restating_would_have_dropped_them(tmp_path):
    """The reason C10 exists: the old rule keeps one row per key."""
    write(tmp_path, rows((0, 1.0), (0, 1.1), (0, 1.2)), AT1)
    assert read(tmp_path, spec=dataclasses.replace(TICK, restate="row")).num_rows == 1


def test_a_newer_write_replaces_the_older_whole(tmp_path):
    write(tmp_path, rows((0, 1.0), (1, 1.1), (2, 1.2)), AT1)
    write(tmp_path, rows((0, 2.0)), AT2)
    assert prices(read(tmp_path)) == [2.0]
    assert prices(read(tmp_path, latest=False)) == [1.0, 1.1, 1.2, 2.0]


def test_as_of_reads_the_write_that_was_newest_then(tmp_path):
    write(tmp_path, rows((0, 1.0), (1, 1.1)), AT1)
    write(tmp_path, rows((0, 2.0)), AT2)
    assert prices(read(tmp_path, as_of=AT1 + dt.timedelta(hours=1))) == [1.0, 1.1]


def test_another_scope_on_the_same_day_is_not_a_restatement(tmp_path):
    write(tmp_path, rows((0, 1.0)), AT1)
    write(tmp_path, rows((0, 2.0), scope="u2"), AT2)
    assert prices(read(tmp_path)) == [1.0, 2.0]


def test_a_newer_write_for_another_day_leaves_this_one(tmp_path):
    write(tmp_path, rows((0, 1.0)), AT1)
    write(tmp_path, rows((0, 2.0), day="2026-01-06"), AT2)
    assert prices(read(tmp_path)) == [1.0, 2.0]


def test_another_symbol_is_its_own_group(tmp_path):
    write(tmp_path, rows((0, 1.0)), AT1)
    write(tmp_path, rows((0, 2.0), symbol="ABC"), AT2)
    assert prices(read(tmp_path)) == [1.0, 2.0]


def test_restating_per_write_needs_a_dated_table(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATED", DATED)
    write(tmp_path, rows((0, 1.0)), AT1)
    with pytest.raises(ValueError, match="not partitioned by date"):
        read(tmp_path)


def test_an_unknown_restate_rule_is_refused(tmp_path):
    write(tmp_path, rows((0, 1.0)), AT1)
    with pytest.raises(ValueError, match="restate must be"):
        read(tmp_path, spec=dataclasses.replace(TICK, restate="column"))


# -- C5: a write streams ----------------------------------------------------


def reader(*tables):
    batches = [b for t in tables for b in t.to_batches()]
    return pa.RecordBatchReader.from_batches(RAW, iter(batches))


def test_a_reader_is_one_write_across_batches_and_days(tmp_path):
    out = write(
        tmp_path,
        reader(
            rows((5, 1.5), (4, 1.4)),
            rows((3, 1.3)),
            rows((2, 2.2), day="2026-01-06"),
        ),
        AT1,
    )
    assert out.rows == 4
    files = sorted((tmp_path / "raw" / "fake" / TICK.name).glob("**/*.parquet"))
    assert len(files) == 2
    assert {store.write_id(f) for f in files} == {out.write_id}
    assert prices(read(tmp_path)) == [1.3, 1.4, 1.5, 2.2]


def test_a_reader_keeps_the_vendor_order(tmp_path):
    """Nothing sorts on the way in: sorting is what would need a whole day in memory."""
    write(tmp_path, reader(rows((5, 1.5)), rows((4, 1.4)), rows((3, 1.3))), AT1)
    (path,) = (tmp_path / "raw" / "fake" / TICK.name).glob("**/*.parquet")
    assert pq.read_table(path).column("px").to_pylist() == [1.5, 1.4, 1.3]


def test_an_empty_reader_writes_nothing(tmp_path):
    out = write(tmp_path, reader(), AT1)
    assert out.rows == 0
    assert not (tmp_path / "raw").exists() or not any((tmp_path / "raw").rglob("*.parquet"))
    assert not any(store.staging_dir(tmp_path).glob("*"))


def test_a_reader_write_reads_like_a_table_write(tmp_path):
    frame = rows((0, 1.0), (1, 1.1))
    write(tmp_path / "a", frame, AT1)
    write(tmp_path / "b", reader(frame), AT1)
    assert read(tmp_path / "a").equals(read(tmp_path / "b"))

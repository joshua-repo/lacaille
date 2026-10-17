"""A write is visible only once something names it.

The ledger entry is the commit for a fill, a `commits/` row for a recording.
Until then the files may be in `raw/` -- renamed, whole, readable by pyarrow --
and still no read sees them. That is what turns "a kill between the write and
the flush" from a store that disagrees with itself into a pile of files nobody
ever read, which `check --repair` can delete without asking anyone.

None of it applies to a store with no `EPOCH`: those read exactly as before.
"""

from __future__ import annotations

import datetime as dt
import os

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from antlia import history
from antlia.history import integrity, ledger, store
from antlia.history.types import EQUITY_EOD, Window

from .fakes import FakeHistory
from .test_recorder import gateway  # noqa: F401 - the fixture

D = dt.date
UTC = dt.UTC
SPAN = ("2026-01-05", "2026-01-16")
LONG_AGO = dt.datetime(2000, 1, 1, tzinfo=UTC)


@pytest.fixture
def src():
    fake = FakeHistory()
    history.register("fake", fake, first=True)
    return fake


def frame(src, start, end):
    window = Window(start, end)
    return src.fetch("equity_eod", "AAPL", window, src.scopes("equity_eod", "AAPL", window)[0])


def write(base, src, start, end, **kw):
    """A write with no ledger entry: what a kill before the flush leaves."""
    return store.write(
        base, "fake", EQUITY_EOD, frame(src, start, end), src.projection("equity_eod")["date"], **kw
    )


def read(base, src, **kw):
    return store.read(base, "fake", EQUITY_EOD, src.projection("equity_eod"), **kw)


def age(paths, hours=2):
    """Make files look old enough for `check` to call them abandoned."""
    then = (dt.datetime.now(UTC) - dt.timedelta(hours=hours)).timestamp()
    for path in paths:
        os.utime(path, (then, then))


def uncommitted(base):
    return [p for p in integrity.check(base) if p.kind == integrity.UNCOMMITTED]


def test_a_write_names_its_files(src, tmp_path):
    written = write(tmp_path, src, D(2026, 1, 5), D(2026, 1, 7))
    assert written.rows == 3
    files = sorted(tmp_path.glob("raw/**/*.parquet"))
    assert len(files) == 3
    assert {store.write_id(f) for f in files} == {written.write_id}


def test_without_an_epoch_an_unrecorded_write_still_reads(src, tmp_path):
    # Today's behaviour, unchanged: the new rule waits for the cutover.
    write(tmp_path, src, D(2026, 1, 5), D(2026, 1, 9))
    assert read(tmp_path, src).num_rows == 5
    assert uncommitted(tmp_path) == []


def test_after_the_epoch_an_unrecorded_write_reads_nothing(src, tmp_path):
    store.write_epoch(tmp_path, LONG_AGO)
    # Five dates, five partitions, five renames: none of them visible.
    write(tmp_path, src, D(2026, 1, 5), D(2026, 1, 9))
    assert read(tmp_path, src).num_rows == 0


def test_an_abandoned_write_is_reported_and_deleted(src, tmp_path):
    store.write_epoch(tmp_path, LONG_AGO)
    write(tmp_path, src, D(2026, 1, 5), D(2026, 1, 9))

    # Young files may be a running fill's next flush: not reported.
    assert uncommitted(tmp_path) == []

    age(tmp_path.glob("raw/**/*.parquet"))
    found = uncommitted(tmp_path)
    assert len(found) == 5 and all(p.repairable for p in found)
    # No mismatch beside it: an uncommitted write was never counted.
    assert not [p for p in integrity.check(tmp_path) if p.kind == integrity.MISMATCH]

    integrity.repair(tmp_path, found)
    assert not list(tmp_path.glob("raw/**/*.parquet"))
    assert integrity.check(tmp_path) == []


def test_a_fill_commits_what_it_wrote(src, tmp_path):
    store.write_epoch(tmp_path, LONG_AGO)
    history.equity_eod("AAPL", *SPAN, store=tmp_path)
    assert read(tmp_path, src).num_rows == 10
    assert integrity.check(tmp_path) == []


def test_a_refetch_after_a_lost_flush_leaves_check_clean(src, tmp_path):
    # The case the old count check could never clear: the lost rows and the
    # re-fetched ones used to add up to a permanent "never recorded".
    store.write_epoch(tmp_path, LONG_AGO)
    write(tmp_path, src, D(2026, 1, 5), D(2026, 1, 9))
    age(tmp_path.glob("raw/**/*.parquet"))

    history.equity_eod("AAPL", *SPAN, store=tmp_path)
    assert read(tmp_path, src, latest=False).num_rows == 10

    found = integrity.check(tmp_path)
    assert {p.kind for p in found} == {integrity.UNCOMMITTED}
    integrity.repair(tmp_path, found)
    assert integrity.check(tmp_path) == []
    assert read(tmp_path, src).num_rows == 10


def test_as_of_waits_for_the_commit(src, tmp_path):
    store.write_epoch(tmp_path, LONG_AGO)
    stamped = dt.datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
    committed = stamped + dt.timedelta(seconds=5)
    written = write(tmp_path, src, D(2026, 1, 5), D(2026, 1, 9), ingested_at=stamped)
    entry = ledger.Entry(
        "fake",
        "equity_eod",
        "AAPL",
        "",
        Window(D(2026, 1, 5), D(2026, 1, 9)),
        written.rows,
        ledger.OK,
        write_id=written.write_id,
    )
    ledger.record(tmp_path, [entry], at=committed)

    # Stamped, but nobody could have read it yet.
    between = stamped + dt.timedelta(seconds=1)
    assert read(tmp_path, src, as_of=between).num_rows == 0
    assert read(tmp_path, src, as_of=committed).num_rows == 5
    # And the moments `as_of` can take are the commits.
    assert store.ingests(tmp_path, "fake", EQUITY_EOD) == [committed]


def test_one_lost_file_of_a_commit_is_a_mismatch(src, tmp_path):
    store.write_epoch(tmp_path, LONG_AGO)
    history.equity_eod("AAPL", *SPAN, store=tmp_path)
    sorted(tmp_path.glob("raw/**/*.parquet"))[2].unlink()
    found = [p for p in integrity.check(tmp_path) if p.kind == integrity.MISMATCH]
    assert len(found) == 1
    assert "lost since it was recorded" in found[0].detail


def legacy(base, src, start, end):
    """Rows and a ledger entry as code before write ids left them."""
    written = write(base, src, start, end)
    old = ledger.SCHEMA.remove(ledger.SCHEMA.get_field_index("write_id"))
    row = {
        "source": ["fake"],
        "table": ["equity_eod"],
        "symbol": ["AAPL"],
        "scope": [""],
        "start": [start],
        "end": [end],
        "rows": [written.rows],
        "status": [ledger.OK],
        "ingested_at": [dt.datetime(2026, 1, 1, tzinfo=UTC)],
        "detail": [""],
    }
    directory = store.ledger_dir(base)
    directory.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pydict(row, schema=old), directory / f"old-{start}.parquet")
    return written


def test_files_before_the_epoch_are_grandfathered(src, tmp_path):
    legacy(tmp_path, src, D(2026, 1, 5), D(2026, 1, 9))
    store.write_epoch(tmp_path, dt.datetime.now(UTC) + dt.timedelta(seconds=1))
    # A new fill beside them, its ledger file a different schema from the old.
    history.equity_eod("AAPL", "2026-01-12", "2026-01-16", store=tmp_path)

    assert read(tmp_path, src).num_rows == 10
    # Read by name across both ledger schemas.
    assert ledger.windows(tmp_path, "fake", "equity_eod", "AAPL") == [
        Window(D(2026, 1, 5), D(2026, 1, 9)),
        Window(D(2026, 1, 12), D(2026, 1, 16)),
    ]
    assert integrity.check(tmp_path) == []


def test_a_legacy_write_never_recorded_is_still_a_mismatch(src, tmp_path):
    # Before the epoch there is no way to tell it from a grandfathered file, so
    # it is counted the old way and found the old way.
    legacy(tmp_path, src, D(2026, 1, 5), D(2026, 1, 9))
    write(tmp_path, src, D(2026, 1, 12), D(2026, 1, 13))
    found = [p for p in integrity.check(tmp_path) if p.kind == integrity.MISMATCH]
    assert len(found) == 1 and "never recorded" in found[0].detail


@pytest.mark.usefixtures("gateway")
def test_a_recording_commits_itself(tmp_path):
    # `record()` is public and puppis calls it with no recorder around it, so
    # the commit cannot wait for an attempt row.
    from antlia import live

    store.write_epoch(tmp_path, LONG_AGO)
    snap = live.option_chain("AAPL", strikes=(190, 200), max_dte=20)
    assert history.record(snap, store=tmp_path) == snap.rows
    quotes = history.option_quotes("AAPL", "2000-01-01", "2100-01-01", store=tmp_path)
    assert quotes.num_rows == snap.rows
    assert integrity.check(tmp_path) == []


def test_the_epoch_refuses_a_busy_store(src, tmp_path):
    history.equity_eod("AAPL", *SPAN, store=tmp_path)
    with pytest.raises(integrity.Busy, match="changed"):
        integrity.begin_epoch(tmp_path)
    assert store.epoch(tmp_path) is None

    age([*tmp_path.glob("raw/**/*.parquet"), *store.ledger_dir(tmp_path).glob("*")])
    leaked = store.staging_dir(tmp_path) / "20260101T000000000000-1-0"
    leaked.mkdir(parents=True)
    with pytest.raises(integrity.Busy, match="staging"):
        integrity.begin_epoch(tmp_path)

    leaked.rmdir()
    at = integrity.begin_epoch(tmp_path)
    assert store.epoch(tmp_path) == at
    # Everything already there stays readable.
    assert read(tmp_path, src).num_rows == 10
    assert integrity.check(tmp_path) == []
    with pytest.raises(integrity.Busy, match="already"):
        integrity.begin_epoch(tmp_path)


def test_the_command_sets_the_epoch_once(tmp_path, capsys):
    from antlia.history.cli import main

    assert main(["--store", str(tmp_path), "check", "--epoch"]) == 0
    assert store.epoch(tmp_path) is not None
    assert main(["--store", str(tmp_path), "check", "--epoch"]) == 2
    assert "already" in capsys.readouterr().out

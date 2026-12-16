"""The contract every history source signs, checked for every registered pair.

For each `(source, table)` the registry serves, the source's vendor-native
fixture (`contract.py`) goes through the real path -- `store.write` with the
source's own `date` expression, then `store.read` with its `projection()` --
and the canonical result is held to the table's declaration:

1. schema: the declared columns, in order, each of the declared type;
2. identity: `right` is C/P, `symbol` is what was requested, and row 0 reads
   as the fixture expects (strike in dollars, the OCC expiration, ...);
3. time: every timestamp is UTC-aware, and a dated table's `date` is the New
   York date of its own stamp, even past 20:00 New York;
4. missing is NULL: no 1.797e308, no INT64_MAX/1e9, no OHLC on a row with no
   volume (P4);
5. venues: a venue column never maps a fixture's code to NULL. It may be
   NULL only where its side has no price (`bid_venue` with `bid`), which is
   how a one-sided quote reads;
6. a table with two or more sources has a parity frame both must match.

A key that is not unique within one fixture write is a warning, not a
failure: a fact about a vendor (P2), which `restate="write"` exists for.
"""

from __future__ import annotations

import datetime as dt
import math
import warnings
from zoneinfo import ZoneInfo

import pyarrow as pa
import pytest

from antlia import history
from antlia.history import registry, store
from antlia.history.errors import AmbiguousSource
from antlia.history.types import DATED, table

from .contract import FIXTURES, PARITY
from .fakes import FakeHistory

NY = ZoneInfo("America/New_York")

#: DuckDB's declared type -> the Arrow type a read must hand back.
ARROW = {
    "VARCHAR": lambda t: pa.types.is_string(t) or pa.types.is_large_string(t),
    "DATE": pa.types.is_date32,
    "DOUBLE": pa.types.is_float64,
    "BIGINT": pa.types.is_int64,
    "BOOLEAN": pa.types.is_boolean,
    "TIMESTAMP WITH TIME ZONE": lambda t: pa.types.is_timestamp(t) and t.tz is not None,
}

#: Values no canonical number may hold: IBKR's "unset", Databento's undefined
#: price after /1e9.
SENTINELS = (1.797e308, 9223372036.854776)

#: The timestamp a dated table's `date` must be the New York date of.
STAMPS = ("stamp", "snapshot_at", "ts")


def registered() -> list[tuple[str, str]]:
    return sorted((name, t) for name in registry.chain() for t in registry.get(name).tables)


def canonical(tmp_path, source: str, name: str):
    src = registry.get(source)
    spec = table(name)
    fixture = FIXTURES[(source, name)]()
    projection = src.projection(name)
    store.write(tmp_path, src.name, spec, fixture.raw, projection.get("date"))
    return spec, fixture, store.read(tmp_path, src.name, spec, projection, latest=False)


def test_every_registered_pair_has_a_fixture():
    missing = [pair for pair in registered() if pair not in FIXTURES]
    assert not missing, f"add a vendor-native fixture to contract.py for {missing}"


def test_a_table_served_twice_has_a_parity_frame():
    served: dict[str, list[str]] = {}
    for source, name in registered():
        served.setdefault(name, []).append(source)
    shared = {t: s for t, s in served.items() if len(s) > 1}
    assert set(shared) <= set(PARITY), f"no parity frame for {sorted(set(shared) - set(PARITY))}"


@pytest.mark.parametrize(("source", "name"), sorted(FIXTURES))
def test_the_projection_meets_the_declaration(tmp_path, source, name):
    spec, fixture, out = canonical(tmp_path, source, name)
    assert out.num_rows == fixture.raw.num_rows

    # 1. schema
    assert out.column_names == list(spec.names)
    for column in spec.all_columns:
        got = out.schema.field(column.name).type
        assert ARROW[column.type](got), f"{column.name}: declared {column.type}, read {got}"

    rows = out.to_pylist()

    # 2. identity
    assert {r[spec.subject] for r in rows} == {fixture.symbol}
    if "right" in spec.names:
        assert {r["right"] for r in rows} <= {"C", "P"}
    first = rows[0]
    for key, want in fixture.expect.items():
        got = first[key]
        if isinstance(want, float):
            assert got == pytest.approx(want), key
        else:
            assert got == want, key

    # 3. time
    stamp = next((s for s in STAMPS if s in spec.names), None)
    for r in rows:
        if spec.name in DATED and stamp and r[stamp] is not None:
            assert r["date"] == r[stamp].astimezone(NY).date(), "date is not the New York date"

    # 4. missing is NULL
    for r in rows:
        for key, value in r.items():
            if isinstance(value, float):
                assert math.isfinite(value) and value not in SENTINELS, f"{key} = {value}"
        if r.get("volume") == 0:
            for price in ("open", "high", "low", "close"):
                if price in r:
                    assert r[price] is None, f"{price} on a row with no volume"

    # 5. venues
    for column in (c for c in spec.names if c == "venue" or c.endswith("_venue")):
        side = column.removesuffix("_venue") if column != "venue" else None
        for r in rows:
            if side is not None and side in r and r[side] is None:
                continue
            assert r[column] is not None, f"{column} unmapped"

    # P2: a fact, not a guarantee
    keys = [tuple(r[k] for k in spec.key) for r in rows]
    if len(set(keys)) != len(keys):
        warnings.warn(f"{source}:{name} key is not unique within one write", stacklevel=1)


def test_a_table_two_sources_serve_must_be_read_with_a_source_named(tmp_path):
    # The chain's order is no answer: ThetaData and a second equity source
    # both serve equity_eod, so naming neither is refused.
    history.register("fake", FakeHistory())
    with pytest.raises(AmbiguousSource, match="thetadata, fake"):
        history.equity_eod("XYZ", "2026-01-05", "2026-01-09", store=tmp_path, fetch=False)
    with pytest.raises(AmbiguousSource):
        history.plan("equity_eod", "XYZ", "2026-01-05", "2026-01-09", store=tmp_path)
    plan = history.plan(
        "equity_eod", "XYZ", "2026-01-05", "2026-01-09", store=tmp_path, source="fake"
    )
    assert plan.source == "fake"


def test_a_table_with_one_source_needs_no_name():
    assert registry.default("rate_daily") == "fred"
    assert registry.default("option_eod") == "thetadata"


def test_a_read_says_which_source_answered_and_how(tmp_path):
    src = FakeHistory()
    history.register("fake", src)
    data = history.equity_eod(
        "XYZ", "2026-01-05", "2026-01-09", store=tmp_path, source="fake", fetch=True
    )
    meta = {k.decode(): v.decode() for k, v in data.schema.metadata.items()}
    assert meta["antlia.source"] == "fake"
    assert meta["antlia.table"] == "equity_eod"
    assert meta["antlia.origin"] == "fetched"
    assert meta["antlia.as_of"] == ""
    assert meta["antlia.latest"] == "true"
    frame = history.equity_eod(
        "XYZ", "2026-01-05", "2026-01-09", store=tmp_path, source="fake", frame="pandas"
    )
    assert frame.attrs["antlia"]["antlia.source"] == "fake"


def test_a_recording_says_it_was_recorded(tmp_path):
    spec, fixture, _ = canonical(tmp_path, "ibkr", "option_quote")
    data = history.option_quotes("XYZ", "2026-03-02", "2026-03-02", store=tmp_path)
    meta = {k.decode(): v.decode() for k, v in data.schema.metadata.items()}
    assert meta["antlia.origin"] == "recorded"
    assert meta["antlia.source"] == "ibkr"


def test_as_of_is_recorded_as_asked(tmp_path):
    src = FakeHistory()
    history.register("fake", src)
    history.equity_eod("XYZ", "2026-01-05", "2026-01-09", store=tmp_path, source="fake")
    at = dt.datetime.now(dt.UTC)
    data = history.equity_eod(
        "XYZ", "2026-01-05", "2026-01-09", store=tmp_path, source="fake", as_of=at
    )
    assert data.schema.metadata[b"antlia.as_of"].decode() == at.isoformat()

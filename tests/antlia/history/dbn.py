"""Small DBN files written with `databento_dbn`, as a Databento batch job delivers them.

For the Databento adapter's tests and its source-contract fixtures. The files
are real DBN (metadata header, symbology, records, zstd), so the adapter's
decoder is tested on the vendor's own format with no network and no key.
Synthetic: the symbols are placeholders, the dates arbitrary.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

UNDEF_PRICE = 9223372036854775807
SCALE = 1_000_000_000


def dbn() -> Any:
    return pytest.importorskip("databento_dbn")


def ns(at: dt.datetime) -> int:
    return int(at.timestamp()) * SCALE + at.microsecond * 1000


def px(dollars: float | None) -> int:
    return UNDEF_PRICE if dollars is None else round(dollars * SCALE)


def occ(root: str, expiration: dt.date, right: str, strike: float) -> str:
    """The 21-character OCC symbol."""
    return f"{root:<6}{expiration:%y%m%d}{right}{round(strike * 1000):08d}"


def write(
    path: Path,
    schema: str,
    records: Sequence[Any],
    *,
    symbols: Sequence[str],
    start: dt.datetime,
    end: dt.datetime,
    stype_in: str = "raw_symbol",
    mappings: dict[str, int] | None = None,
) -> Path:
    """One DBN file, zstd-compressed when the name ends in `.zst`."""
    d = dbn()
    day = start.astimezone(dt.UTC).date()
    maps = [
        SimpleNamespace(
            raw_symbol=raw,
            intervals=[
                SimpleNamespace(
                    start_date=day, end_date=day + dt.timedelta(days=1), symbol=str(iid)
                )
            ],
        )
        for raw, iid in (mappings or {}).items()
    ]
    meta = d.Metadata(
        dataset="OPRA.PILLAR",
        start=ns(start),
        end=ns(end),
        stype_in=d.SType(stype_in),
        stype_out=d.SType.INSTRUMENT_ID,
        schema=d.Schema(schema),
        symbols=list(symbols),
        mappings=maps,
    )
    data = meta.encode() + b"".join(bytes(r) for r in records)
    if path.name.endswith(".zst"):
        import zstandard

        data = zstandard.ZstdCompressor().compress(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def definition(
    raw: str,
    iid: int,
    at: dt.datetime,
    *,
    publisher: int = 30,
    multiplier: int = 100,
    tick: float = 0.01,
) -> Any:
    d = dbn()
    right = d.InstrumentClass.CALL if raw[12] == "C" else d.InstrumentClass.PUT
    expiration = dt.datetime.strptime(raw[6:12], "%y%m%d").replace(tzinfo=dt.UTC)
    return d.InstrumentDefMsg(
        publisher,
        iid,
        ns(at),
        ns(at) + 1000,
        px(tick),
        SCALE,
        raw,
        raw[:6].strip(),
        "OPT",
        right,
        d.SecurityUpdateAction.ADD,
        expiration=ns(expiration),
        strike_price=int(raw[13:]) * 1_000_000,
        contract_multiplier=multiplier,
        underlying=raw[:6].strip(),
        exchange="OPRA",
    )


def _level(bid: float | None, ask: float | None, sizes: tuple[int, int], venues: tuple[int, int]):
    d = dbn()
    return d.ConsolidatedBidAskPair(
        bid_px=px(bid),
        ask_px=px(ask),
        bid_sz=0 if bid is None else sizes[0],
        ask_sz=0 if ask is None else sizes[1],
        bid_pb=0 if bid is None else venues[0],
        ask_pb=0 if ask is None else venues[1],
    )


def quote(
    iid: int,
    at: dt.datetime,
    bid: float | None,
    ask: float | None,
    *,
    sizes: tuple[int, int] = (10, 12),
    venues: tuple[int, int] = (22, 26),
) -> Any:
    """One `cmbp-1` record: an NBBO change."""
    d = dbn()
    return d.CMBP1Msg(
        d.RType.CMBP_1,
        venues[0],
        iid,
        ns(at),
        px(bid),
        sizes[0],
        d.Action.ADD,
        d.Side.BID,
        ns(at) + 5000,
        levels=_level(bid, ask, sizes, venues),
    )


def sampled(iid: int, at: dt.datetime, bid: float | None, ask: float | None, **kw: Any) -> Any:
    """One `cbbo-1s` record."""
    d = dbn()
    return d.CBBOMsg(
        d.RType.CBBO_1S,
        30,
        iid,
        ns(at),
        UNDEF_PRICE,
        0,
        d.Side.NONE,
        ns(at) + 5000,
        levels=_level(bid, ask, kw.get("sizes", (10, 12)), kw.get("venues", (22, 26))),
    )


def trade(
    iid: int,
    at: dt.datetime,
    price: float,
    size: int,
    bid: float | None,
    ask: float | None,
    *,
    venue: int = 26,
) -> Any:
    """One `tcbbo` record: a trade with the NBBO at that moment."""
    d = dbn()
    return d.CBBOMsg(
        d.RType.TCBBO,
        venue,
        iid,
        ns(at),
        px(price),
        size,
        d.Side.NONE,
        ns(at) + 5000,
        levels=_level(bid, ask, (10, 12), (22, 26)),
    )

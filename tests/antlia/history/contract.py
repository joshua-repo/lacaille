"""Vendor-native fixtures for the source contract, one per (source, table).

Each fixture is a few synthetic rows **in the vendor's own raw shape** --
exactly what that adapter's `fetch()` hands to `store.write`, including the
columns it appends from the request -- plus the canonical values a correct
projection must produce for the first row. No researched symbol, window or
result: the symbols are placeholders and the dates are arbitrary.

A new source, or a new table on an existing source, adds its fixture here.
`test_source_contract.py` fails for any registered pair without one.

Built as Python rather than stored as Parquet files because the raw shape is
easiest to review next to the projection it feeds; the bytes `store.write`
receives are the same either way.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa

NY = ZoneInfo("America/New_York")
UTC = dt.UTC


@dataclass(frozen=True)
class Fixture:
    """A raw frame, the symbol it was requested for, and what row 0 must read as."""

    raw: pa.Table
    symbol: str
    expect: dict[str, Any] = field(default_factory=dict)


def _ny(day: dt.date, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour, minute), NY)


#: A session late enough in the New York evening that the UTC date is the
#: next day: a `date` cast in the wrong zone lands a day late.
LATE = _ny(dt.date(2026, 3, 2), 21, 30)


def _thetadata_eod(symbol: str | None, extra: dict[str, list[Any]]) -> pa.Table:
    created = pa.array([LATE, LATE], type=pa.timestamp("us", tz="UTC"))
    columns: dict[str, Any] = {
        "created": created,
        "last_trade": pa.array([_ny(LATE.date(), 15, 59)] * 2, type=pa.timestamp("us", tz="UTC")),
        "open": [5.0, 0.0],
        "high": [6.0, 0.0],
        "low": [4.5, 0.0],
        "close": [5.5, 0.0],
        "volume": pa.array([100, 0], type=pa.int64()),
        "count": pa.array([10, 0], type=pa.int64()),
        "bid_size": pa.array([1, 2], type=pa.int64()),
        "bid_exchange": pa.array([7, 7], type=pa.int64()),
        "bid": [5.4, 3.7],
        "bid_condition": pa.array([50, 50], type=pa.int64()),
        "ask_size": pa.array([3, 4], type=pa.int64()),
        "ask_exchange": pa.array([65, 65], type=pa.int64()),
        "ask": [5.6, 3.9],
        "ask_condition": pa.array([50, 50], type=pa.int64()),
        **extra,
    }
    if symbol is not None:
        columns["symbol"] = [symbol, symbol]
    return pa.table(columns)


def thetadata_equity_eod() -> Fixture:
    # Both rows traded: a no-trade equity session does not occur, and P4's
    # NULL-on-no-volume applies to option_eod only.
    raw = _thetadata_eod("XYZ", {})
    traded: dict[str, list[Any]] = {
        "open": [5.0, 3.6],
        "high": [6.0, 3.9],
        "low": [4.5, 3.5],
        "close": [5.5, 3.8],
        "volume": [100, 50],
        "count": [10, 5],
    }
    for name, values in traded.items():
        typed = pa.array(values, type=raw.schema.field(name).type)
        raw = raw.set_column(raw.column_names.index(name), name, typed)
    # Two sessions, so the key (date, symbol) is unique within the write.
    created = pa.array([LATE, LATE + dt.timedelta(days=1)], type=pa.timestamp("us", tz="UTC"))
    raw = raw.set_column(raw.column_names.index("created"), "created", created)
    return Fixture(
        raw,
        "XYZ",
        {"symbol": "XYZ", "date": LATE.date(), "close": 5.5, "trades": 10},
    )


def thetadata_option_eod() -> Fixture:
    raw = _thetadata_eod(
        None,
        {
            "symbol": ["XYZ", "XYZ"],
            "expiration": ["2026-03-20", "2026-03-20"],
            "strike": [100.0, 100.0],
            "right": ["CALL", "PUT"],
        },
    )
    return Fixture(
        raw,
        "XYZ",
        {
            "symbol": "XYZ",
            "date": LATE.date(),
            "expiration": dt.date(2026, 3, 20),
            "strike": 100.0,
            "right": "C",
            "close": 5.5,
        },
    )


def thetadata_expirations() -> Fixture:
    raw = pa.table({"symbol": ["XYZ", "XYZ"], "expiration": ["2026-03-20", "2026-04-17"]})
    return Fixture(raw, "XYZ", {"symbol": "XYZ", "expiration": dt.date(2026, 3, 20)})


def fred_rate_daily() -> Fixture:
    raw = pa.table(
        {
            "realtime_start": ["2026-03-04", "2026-03-04"],
            "realtime_end": ["2026-03-04", "2026-03-04"],
            "date": ["2026-03-02", "2026-03-03"],
            "value": ["4.22", "."],
            "series": ["UST_3M", "UST_3M"],
            "series_id": ["DGS3MO", "DGS3MO"],
        }
    )
    return Fixture(raw, "UST_3M", {"series": "UST_3M", "date": dt.date(2026, 3, 2), "rate": 0.0422})


def _yahoo_days(*days: dt.date) -> pa.Array:
    return pa.array([_ny(d, 0) for d in days], type=pa.timestamp("ns", tz="America/New_York"))


def yfinance_split() -> Fixture:
    raw = pa.table(
        {"Date": _yahoo_days(dt.date(2026, 3, 2)), "Stock Splits": [4.0], "symbol": ["XYZ"]}
    )
    return Fixture(raw, "XYZ", {"symbol": "XYZ", "date": dt.date(2026, 3, 2), "ratio": 4.0})


def yfinance_dividend() -> Fixture:
    raw = pa.table(
        {
            "Date": _yahoo_days(dt.date(2026, 3, 2)),
            "Dividends": [0.25],
            "symbol": ["XYZ"],
            "currency": ["USD"],
        }
    )
    return Fixture(raw, "XYZ", {"symbol": "XYZ", "amount": 0.25, "currency": "USD"})


def yfinance_earnings() -> Fixture:
    raw = pa.table(
        {
            "Earnings Date": pa.array(
                [_ny(dt.date(2026, 3, 2), 16)], type=pa.timestamp("ns", tz="America/New_York")
            ),
            "EPS Estimate": [1.0],
            "Reported EPS": [1.1],
            "Surprise(%)": [10.0],
            "symbol": ["XYZ"],
        }
    )
    return Fixture(raw, "XYZ", {"symbol": "XYZ", "date": dt.date(2026, 3, 2), "surprise": 0.1})


def ibkr_option_quote() -> Fixture:
    snap = _ny(dt.date(2026, 3, 2), 10)
    row: dict[str, Any] = {
        "conId": 1,
        "symbol": "XYZ",
        "lastTradeDateOrContractMonth": "20260320",
        "strike": 100.0,
        "right": "C",
        "multiplier": "100",
        "exchange": "SMART",
        "currency": "USD",
        "localSymbol": "XYZ   260320C00100000",
        "tradingClass": "XYZ",
        "time": snap,
        "bid": 5.4,
        "bidSize": 1.0,
        "ask": 5.6,
        "askSize": 3.0,
        "last": -1.0,
        "lastSize": 0.0,
        "volume": 10.0,
        "close": 1.797e308,
        "modelGreeks.impliedVol": None,
        "modelGreeks.delta": None,
        "modelGreeks.gamma": None,
        "modelGreeks.vega": None,
        "modelGreeks.theta": None,
        "modelGreeks.undPrice": None,
        "modelGreeks.optPrice": None,
        "modelGreeks.pvDividend": None,
    }
    raw = pa.Table.from_pylist([row]).append_column(
        "snapshot_at", pa.array([snap], type=pa.timestamp("us", tz="UTC"))
    )
    for name in [n for n in raw.column_names if n.startswith("modelGreeks.")]:
        index = raw.column_names.index(name)
        raw = raw.set_column(index, name, pa.array([None], type=pa.float64()))
    return Fixture(
        raw,
        "XYZ",
        {
            "symbol": "XYZ",
            "expiration": dt.date(2026, 3, 20),
            "strike": 100.0,
            "right": "C",
            "last": None,
        },
    )


#: (source, table) -> fixture builder.
FIXTURES = {
    ("thetadata", "equity_eod"): thetadata_equity_eod,
    ("thetadata", "option_eod"): thetadata_option_eod,
    ("thetadata", "expirations"): thetadata_expirations,
    ("fred", "rate_daily"): fred_rate_daily,
    ("yfinance", "split"): yfinance_split,
    ("yfinance", "dividend"): yfinance_dividend,
    ("yfinance", "earnings"): yfinance_earnings,
    ("ibkr", "option_quote"): ibkr_option_quote,
}

#: table -> the canonical frame every source of it must project its fixture
#: to. Required for a table with two or more sources; none has two today.
PARITY: dict[str, Any] = {}

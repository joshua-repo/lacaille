"""Research > Data's tables: the store's rows, a small recent table by default, and a search.

Everything reads through `antlia.history.browse()`: no plan and **never a
fetch**, so nothing on the page can spend a metered request. That also means
no completeness promise -- these tables show what is held, which is what a
person looking wants; a backtest reads antlia's complete reads instead.

The defaults answer "what came in last": the most recently written symbol of
each table, its latest sessions (eq) or its latest session's nearest
expiration around the money (options).
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

#: Rows a search returns at most. The page is for looking, not for export.
MAX_ROWS = 200
EQ_SESSIONS = 10
#: Strikes nearest the close in the default option table, each with both rights.
OPTION_STRIKES = 10
#: How far back from a symbol's last held day to look for its latest session.
LOOKBACK = dt.timedelta(days=21)

EQ_COLUMNS = ["date", "symbol", "open", "high", "low", "close", "volume"]
OPTION_COLUMNS = [
    "date",
    "expiration",
    "dte",
    "strike",
    "right",
    "bid",
    "ask",
    "mid",
    "close",
    "volume",
]


def _date(value: Any) -> dt.date | None:
    if value in (None, ""):
        return None
    return value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value))


def _latest(table: str, store: str | Path | None) -> tuple[str, dt.date] | None:
    """The table's most recently written symbol and the last day it holds."""
    from antlia import history

    held = [h for h in history.holdings(store=store) if h.table == table and h.held]
    if not held:
        return None
    newest = max(held, key=lambda h: h.last_write or dt.datetime.min.replace(tzinfo=dt.UTC))
    return newest.symbol, max(w.end for w in newest.held)


def _jsonable(rows: list[dict[str, Any]], columns: list[str]) -> list[dict[str, Any]]:
    return [
        {c: (r.get(c).isoformat() if isinstance(r.get(c), dt.date) else r.get(c)) for c in columns}
        for r in rows
    ]


def _answer(
    table: str, query: dict, rows: list[dict], columns: list[str], *, default: bool
) -> dict:
    truncated = len(rows) > MAX_ROWS
    return {
        "table": table,
        "query": {k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in query.items()},
        "default": default,
        "columns": columns,
        "rows": _jsonable(rows[:MAX_ROWS], columns),
        "truncated": truncated,
    }


def eq_rows(
    symbol: str | None = None,
    start: Any = None,
    end: Any = None,
    *,
    store: str | Path | None = None,
) -> dict:
    """Daily bars, newest first. With no symbol: the latest-written one's last sessions."""
    from antlia import history

    default = not symbol
    if default:
        latest = _latest("equity_eod", store)
        if latest is None:
            return _answer("equity_eod", {}, [], EQ_COLUMNS, default=True)
        symbol, held_end = latest
        end = held_end
        start = held_end - LOOKBACK
    symbol = symbol.strip().upper()
    end = _date(end) or dt.date.today()
    start = _date(start) or end - dt.timedelta(days=30)
    limit = EQ_SESSIONS if default else MAX_ROWS + 1
    rows = history.browse("equity_eod", symbol, start, end, limit=limit, store=store).to_pylist()
    query = {"symbol": symbol, "start": start, "end": end}
    return _answer("equity_eod", query, rows, EQ_COLUMNS, default=default)


def _with_mid_and_dte(rows: list[dict]) -> list[dict]:
    for r in rows:
        bid, ask = r.get("bid"), r.get("ask")
        r["mid"] = (
            (bid + ask) / 2 if bid is not None and ask is not None and bid > 0 and ask > 0 else None
        )
        r["dte"] = (r["expiration"] - r["date"]).days
    return rows


def _spot(symbol: str, day: dt.date, store: str | Path | None) -> float | None:
    from antlia import history

    bars = history.browse("equity_eod", symbol, day, day, limit=1, store=store).to_pylist()
    return bars[0]["close"] if bars and bars[0]["close"] else None


def option_rows(
    symbol: str | None = None,
    date: Any = None,
    expiration: Any = None,
    strike_lo: float | None = None,
    strike_hi: float | None = None,
    right: str | None = None,
    *,
    store: str | Path | None = None,
) -> dict:
    """One session's chain. With no date: the symbol's latest held session; with
    no symbol: the latest-written one's. With no filter at all, the nearest
    expiration on or after the session and the strikes around that day's close."""
    from antlia import history

    default = not symbol
    held_end = None
    if default:
        latest = _latest("option_eod", store)
        if latest is None:
            return _answer("option_eod", {}, [], OPTION_COLUMNS, default=True)
        symbol, held_end = latest
    symbol = symbol.strip().upper()
    day = _date(date)
    if day is None:
        end = held_end or dt.date.today()
        newest = history.browse("option_eod", symbol, end - LOOKBACK, end, limit=1, store=store)
        if not newest.num_rows:
            query = {"symbol": symbol}
            return _answer("option_eod", query, [], OPTION_COLUMNS, default=default)
        day = newest.column("date")[0].as_py()

    strikes = None
    if strike_lo is not None or strike_hi is not None:
        strikes = (float(strike_lo or 0.0), float(strike_hi or 1e12))
    unfiltered = expiration in (None, "") and strikes is None and not right
    rows = history.browse(
        "option_eod",
        symbol,
        day,
        day,
        expiration=_date(expiration),
        right=right or None,
        strikes=strikes,
        store=store,
    ).to_pylist()

    if unfiltered and rows:
        # The small table: nearest expiration, strikes around the close.
        ahead = [r["expiration"] for r in rows if r["expiration"] >= day]
        nearest = min(ahead) if ahead else max(r["expiration"] for r in rows)
        rows = [r for r in rows if r["expiration"] == nearest]
        listed = sorted({r["strike"] for r in rows})
        spot = _spot(symbol, day, store) or listed[len(listed) // 2]
        around = set(sorted(listed, key=lambda k: abs(k - spot))[:OPTION_STRIKES])
        rows = [r for r in rows if r["strike"] in around]
        expiration = nearest

    rows.sort(key=lambda r: (r["expiration"], r["strike"], r["right"]))
    query = {
        "symbol": symbol,
        "date": day,
        "expiration": _date(expiration),
        "strike_lo": strike_lo,
        "strike_hi": strike_hi,
        "right": right or None,
    }
    answer = _answer("option_eod", query, _with_mid_and_dte(rows), OPTION_COLUMNS, default=default)
    answer["small"] = unfiltered
    return answer

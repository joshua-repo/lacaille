"""yfinance as a history source: splits, dividends, earnings dates.

Serves three event tables -- `split`, `dividend`, `earnings` -- and no prices.
Yahoo's prices are adjusted; ThetaData stays the truth for `equity_eod`.

`raw/` keeps Yahoo's answer as sent: the Series or frame with its index as a
column, under Yahoo's own names (`Date`, `Stock Splits`, `Dividends`,
`Earnings Date`, `EPS Estimate`, `Reported EPS`, `Surprise(%)`), plus the
request's `symbol` and, on dividends, the listing's `currency`. The percent to
decimal and the ex-date's New York day are in the projection, at read time.

## Vendor facts, measured 2026-10-17 on yfinance 1.7.0

- **Yahoo restates history after every split.** AAPL's 2012-08-09 dividend
  reads 0.094643 (the cash was $2.65, divided by 7 and by 4), and EPS is
  adjusted and *then rounded to two decimals* (NVDA's 2007 EPS reads 0.01).
  The first fetch is the most precise copy there will be; a `refresh` after a
  split appends the re-adjusted one, and `as_of` keeps the old.
- **Yahoo's "split" is a price adjustment factor.** GE's 1:8 reverse is
  0.125, and its 2023 and 2024 spin-offs appear too, as 1.281 and 1.253.
  Nothing in the answer tells the two apart.
- **No window can be asked for.** Splits and dividends come back whole, and
  earnings dates `limit=` rows at a time, newest first. Rows outside the
  requested window are dropped here: the selection FRED does on its server.
- **An empty answer proves nothing.** An unknown symbol is `None` from the
  event calls and an empty frame from `history()`; an outage is empty too. So
  every request first asks for five days of prices, and only a symbol Yahoo is
  answering for right now may have its empty event list settled.
- **ETFs have no earnings**: `get_earnings_dates` is `None`. The guard's
  `history_metadata["instrumentType"]` says `ETF`, which makes that an answer.
"""

from __future__ import annotations

import datetime as dt
from typing import Any
from zoneinfo import ZoneInfo

from antlia import auth
from antlia.history.base import HistorySource, Scope, arrow, context
from antlia.history.engine import pa
from antlia.history.errors import IngestFailed
from antlia.history.types import Window

_NY = "America/New_York"

#: When a New York business day counts as over.
CLOSE = dt.time(17, 0)

#: Business days `earnings` waits after an announcement, so Yahoo has filled
#: `Reported EPS` before the ledger settles the row for good.
EARNINGS_LAG = 3

#: Earnings rows asked for per request. 100 reached 2002 for NVDA.
EARNINGS_LIMIT = 100

#: Yahoo's name for each table's event column, on a Series it returns.
_SERIES = {"split": ("splits", "Stock Splits"), "dividend": ("dividends", "Dividends")}

_DAY = f"CAST(timezone('{_NY}', \"Date\") AS DATE)"


def _number(column: str) -> str:
    """A Yahoo float column with its NaN read as NULL: missing is never a number."""
    return f"NULLIF(\"{column}\", 'NaN'::DOUBLE)"


def _previous_business_day(day: dt.date) -> dt.date:
    day -= dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day


def published_through(now: dt.datetime, lag: int) -> dt.date:
    """The last New York business day over by `now`, less `lag` business days."""
    local = now.astimezone(ZoneInfo(_NY))
    day = local.date()
    if local.time() < CLOSE or day.weekday() >= 5:
        day = _previous_business_day(day)
    for _ in range(lag):
        day = _previous_business_day(day)
    return day


def yahoo_symbol(symbol: str) -> str:
    """Yahoo's spelling of a canonical symbol: a class share is `BRK-B`, not `BRK.B`."""
    return symbol.replace(".", "-")


def _local_day(value: Any) -> dt.date:
    """The New York day of one of Yahoo's tz-aware index stamps."""
    day: dt.date = value.tz_convert(_NY).date() if value.tzinfo else value.date()
    return day


class YFinanceHistory(HistorySource):
    name = "yfinance"
    auth_source = "yfinance"
    extra = "yfinance"
    package = "yfinance"
    tables = frozenset({"split", "dividend", "earnings"})

    def latest(self, table: str) -> dt.date | None:
        lag = EARNINGS_LAG if table == "earnings" else 0
        return published_through(dt.datetime.now(dt.UTC), lag)

    def scopes(self, table: str, symbol: str, window: Window, **options: Any) -> list[Scope]:
        return [Scope()]

    def fetch(self, table: str, symbol: str, window: Window, scope: Scope) -> pa.Table | None:
        if table not in self.tables:
            raise IngestFailed(self.name, f"{self.name} cannot serve table {table!r}")
        asked = yahoo_symbol(symbol)
        try:
            with auth.session(self.auth_source) as yf:
                ticker = yf.ticker(asked)
                meta = self._guard(yf, ticker, symbol, asked)
                yf.acquire()
                if table == "earnings":
                    return self._earnings(ticker, meta, symbol, window)
                return self._events(ticker, table, meta, symbol, window)
        except IngestFailed:
            raise
        except Exception as exc:
            raise IngestFailed(self.name, f"{symbol}: {type(exc).__name__}: {exc}") from exc

    def _guard(self, yf: Any, ticker: Any, symbol: str, asked: str) -> dict[str, Any]:
        """Prove Yahoo is answering for this symbol now, or fail.

        Without it an empty event list is ambiguous between "none", "no such
        symbol" and "Yahoo is throttling", and the ledger would settle all
        three as the first, for good.
        """
        bars = ticker.history(period="5d")
        if bars is None or len(bars) == 0:
            raise IngestFailed(
                self.name,
                f"{symbol}: no price history from Yahoo for {asked!r} -- an unknown or "
                "delisted symbol, or Yahoo refusing; an empty event list cannot be trusted",
            )
        yf.acquire()
        return dict(ticker.history_metadata or {})

    def _events(
        self, ticker: Any, table: str, meta: dict[str, Any], symbol: str, window: Window
    ) -> pa.Table | None:
        attribute, column = _SERIES[table]
        series = getattr(ticker, attribute)
        if series is None or len(series) == 0:
            return None
        kept = series[[_local_day(t) in window for t in series.index]]
        if len(kept) == 0:
            return None
        frame = arrow(kept.rename(column).rename_axis("Date").reset_index())
        if frame is None:
            return None
        extra: dict[str, Any] = {"symbol": symbol}
        if table == "dividend":
            extra["currency"] = meta.get("currency")
        return context(frame, **extra)

    def _earnings(
        self, ticker: Any, meta: dict[str, Any], symbol: str, window: Window
    ) -> pa.Table | None:
        rows = ticker.get_earnings_dates(limit=EARNINGS_LIMIT)
        if rows is None or len(rows) == 0:
            # An ETF has none; after a good guard, an equity with none is
            # taken at its word too.
            return None
        oldest = min(_local_day(t) for t in rows.index)
        if len(rows) >= EARNINGS_LIMIT and window.start < oldest:
            kind = meta.get("instrumentType", "symbol")
            raise IngestFailed(
                self.name,
                f"{symbol}: {EARNINGS_LIMIT} earnings rows reach back only to {oldest}, and "
                f"the window starts {window.start}; before that this {kind} is unknown, not "
                "empty",
            )
        kept = rows[[_local_day(t) in window for t in rows.index]]
        if len(kept) == 0:
            return None
        frame = arrow(kept.rename_axis("Earnings Date").reset_index())
        return None if frame is None else context(frame, symbol=symbol)

    def projection(self, table: str) -> dict[str, str]:
        if table == "split":
            return {"date": _DAY, "symbol": '"symbol"', "ratio": '"Stock Splits"'}
        if table == "dividend":
            return {
                "date": _DAY,
                "symbol": '"symbol"',
                "amount": '"Dividends"',
                "currency": '"currency"',
            }
        if table == "earnings":
            return {
                "date": f"CAST(timezone('{_NY}', \"Earnings Date\") AS DATE)",
                "symbol": '"symbol"',
                "stamp": '"Earnings Date"',
                "eps_estimate": _number("EPS Estimate"),
                "eps_reported": _number("Reported EPS"),
                "surprise": f"{_number('Surprise(%)')} / 100",
            }
        raise KeyError(f"{self.name} has no projection for {table!r}")

    def verify(self) -> str:
        return auth.verify(self.auth_source)

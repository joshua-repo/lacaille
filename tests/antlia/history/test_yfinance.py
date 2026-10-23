"""yfinance as a history source: splits, dividends, earnings, with no network.

The fake answers in Yahoo's own shapes, measured 2026-10-17 on yfinance 1.7.0:
a Series named `Stock Splits` / `Dividends` on a tz-aware `Date` index, an
earnings frame on an `Earnings Date` index, `None` for an unknown symbol, and
an empty Series for a symbol with no events.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import math
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from antlia import auth, history
from antlia.history import registry, store
from antlia.history.errors import IngestFailed
from antlia.history.yfinance import YFinanceHistory, published_through

pd = pytest.importorskip("pandas")

D = dt.date
NY = ZoneInfo("America/New_York")
UTC = dt.UTC


def at(day: str, hour: int = 9, minute: int = 30) -> Any:
    return pd.Timestamp(f"{day} {hour:02d}:{minute:02d}", tz="America/New_York")


def events(name: str, rows: dict[str, float]) -> Any:
    if not rows:
        return pd.Series([], dtype=object, name=name)
    index = pd.DatetimeIndex([at(d) for d in rows], name="Date")
    return pd.Series(list(rows.values()), index=index, name=name)


def earnings(rows: list[tuple[Any, float, float, float]]) -> Any:
    index = pd.DatetimeIndex([r[0] for r in rows], name="Earnings Date")
    return pd.DataFrame(
        {
            "EPS Estimate": [r[1] for r in rows],
            "Reported EPS": [r[2] for r in rows],
            "Surprise(%)": [r[3] for r in rows],
        },
        index=index,
    ).sort_index(ascending=False)


class FakeTicker:
    def __init__(self, symbol, *, splits=None, dividends=None, earnings=None, kind="EQUITY"):
        self.symbol = symbol
        self.splits = splits
        self.dividends = dividends
        self._earnings = earnings
        self.kind = kind
        self.alive = True
        self.limits: list[int] = []

    def history(self, period="1mo"):
        if not self.alive:
            return pd.DataFrame()
        index = pd.DatetimeIndex([at("2026-10-16", 0, 0)], name="Date")
        return pd.DataFrame({"Close": [100.0]}, index=index)

    @property
    def history_metadata(self):
        if not self.alive:
            return {}
        return {"instrumentType": self.kind, "symbol": self.symbol, "currency": "USD"}

    def get_earnings_dates(self, limit=12):
        self.limits.append(limit)
        if self._earnings is None:
            return None
        return self._earnings.head(limit)


class FakeHandle:
    def __init__(self, tickers):
        self.tickers = tickers
        self.asked: list[str] = []
        self.paced = 0

    def acquire(self, tokens=1.0, timeout=None):
        self.paced += 1
        return True

    def ticker(self, symbol):
        self.asked.append(symbol)
        if symbol in self.tickers:
            return self.tickers[symbol]
        # What Yahoo does with a name it does not know.
        dead = FakeTicker(symbol)
        dead.alive = False
        return dead


@pytest.fixture
def yahoo(monkeypatch):
    nvda = FakeTicker(
        "NVDA",
        splits=events("Stock Splits", {"2021-07-20": 4.0, "2024-06-10": 10.0}),
        dividends=events("Dividends", {"2024-03-05": 0.016, "2024-06-11": 0.01}),
        earnings=earnings(
            [
                (at("2099-02-25", 16, 0), 9.99, math.nan, math.nan),
                (at("2024-05-22", 16, 0), 5.59, 6.12, 9.48),
                (at("2024-02-21", 16, 0), 4.59, 5.16, 12.42),
            ]
        ),
    )
    handle = FakeHandle(
        {
            "NVDA": nvda,
            "GE": FakeTicker("GE", splits=events("Stock Splits", {"2021-08-02": 0.125})),
            "SPY": FakeTicker("SPY", splits=events("Stock Splits", {}), kind="ETF"),
            "SOXX": FakeTicker("SOXX", earnings=None, kind="ETF"),
            "BRK-B": FakeTicker("BRK-B", splits=events("Stock Splits", {"2010-01-21": 50.0})),
        }
    )

    @contextlib.contextmanager
    def session(*args, **kwargs):
        yield handle

    monkeypatch.setattr(auth, "session", session)
    history.register("yfinance", YFinanceHistory())
    return handle


def test_splits_read_back_on_the_ex_date(yahoo, tmp_path):
    out = history.splits("NVDA", "2020-01-01", "2024-12-31", store=tmp_path).to_pydict()
    assert out["date"] == [D(2021, 7, 20), D(2024, 6, 10)]
    assert out["ratio"] == [4.0, 10.0]
    assert out["symbol"] == ["NVDA", "NVDA"]
    assert set(out["source"]) == {"yfinance"}


def test_a_reverse_split_is_a_ratio_below_one(yahoo, tmp_path):
    out = history.splits("GE", "2021-01-01", "2021-12-31", store=tmp_path)
    assert out.column("ratio").to_pylist() == [0.125]


def test_rows_outside_the_window_are_not_kept(yahoo, tmp_path):
    out = history.splits("NVDA", "2022-01-01", "2024-12-31", store=tmp_path)
    assert out.column("date").to_pylist() == [D(2024, 6, 10)]
    # Not hidden by the read: never written, so the store and ledger agree.
    held = store.read(
        tmp_path,
        "yfinance",
        history.types.table("split"),
        YFinanceHistory().projection("split"),
    )
    assert held.num_rows == 1


def test_dividends_carry_the_listing_currency(yahoo, tmp_path):
    out = history.dividends("NVDA", "2024-01-01", "2024-12-31", store=tmp_path).to_pydict()
    assert out["amount"] == [0.016, 0.01]
    assert out["currency"] == ["USD", "USD"]


def test_earnings_keep_the_time_and_the_surprise_as_a_decimal(yahoo, tmp_path):
    out = history.earnings("NVDA", "2024-01-01", "2024-12-31", store=tmp_path).to_pydict()
    assert out["date"] == [D(2024, 2, 21), D(2024, 5, 22)]
    assert out["eps_reported"] == [5.16, 6.12]
    assert out["surprise"] == pytest.approx([0.1242, 0.0948])
    stamp = out["stamp"][0].astimezone(NY)
    assert (stamp.hour, stamp.minute) == (16, 0)


def test_an_empty_guard_fails_and_settles_nothing(yahoo, tmp_path):
    yahoo.tickers["NVDA"].alive = False
    with pytest.raises(IngestFailed, match="no price history"):
        history.splits("NVDA", "2020-01-01", "2024-12-31", store=tmp_path)
    cov = history.coverage("split", "NVDA", "2020-01-01", "2024-12-31", store=tmp_path)
    assert cov.missing and not cov.held


def test_an_unknown_symbol_fails_loudly(yahoo, tmp_path):
    with pytest.raises(IngestFailed, match="ZZZZ"):
        history.splits("ZZZZ", "2020-01-01", "2024-12-31", store=tmp_path)


def test_no_events_is_settled_empty(yahoo, tmp_path):
    out = history.splits("SPY", "2020-01-01", "2024-12-31", store=tmp_path)
    assert out.num_rows == 0
    assert history.coverage("split", "SPY", "2020-01-01", "2024-12-31", store=tmp_path).complete


def test_an_etf_has_no_earnings_and_that_is_an_answer(yahoo, tmp_path):
    out = history.earnings("SOXX", "2020-01-01", "2024-12-31", store=tmp_path)
    assert out.num_rows == 0
    assert history.coverage("earnings", "SOXX", "2020-01-01", "2024-12-31", store=tmp_path).complete


def test_a_full_page_short_of_the_window_does_not_settle(yahoo, tmp_path, monkeypatch):
    from antlia.history import yfinance as adapter

    monkeypatch.setattr(adapter, "EARNINGS_LIMIT", 2)
    with pytest.raises(IngestFailed, match="reach"):
        history.earnings("NVDA", "2020-01-01", "2024-12-31", store=tmp_path)
    assert yahoo.tickers["NVDA"].limits == [2]


def test_a_class_share_is_asked_for_in_yahoos_spelling(yahoo, tmp_path):
    out = history.splits("BRK.B", "2010-01-01", "2010-12-31", store=tmp_path)
    assert "BRK-B" in yahoo.asked
    assert out.column("symbol").to_pylist() == ["BRK.B"]


def test_a_restated_dividend_is_a_new_version(yahoo, tmp_path):
    history.fill("dividend", "NVDA", "2024-01-01", "2024-12-31", store=tmp_path)
    first = history.ingests("dividend", "NVDA", store=tmp_path)[-1]
    # Yahoo re-adjusts every past amount after a split.
    yahoo.tickers["NVDA"].dividends = events(
        "Dividends", {"2024-03-05": 0.0016, "2024-06-11": 0.001}
    )
    history.fill("dividend", "NVDA", "2024-01-01", "2024-12-31", store=tmp_path, refresh=True)

    now = history.dividends("NVDA", "2024-01-01", "2024-12-31", store=tmp_path, fetch=False)
    assert now.column("amount").to_pylist() == [0.0016, 0.001]
    then = history.dividends(
        "NVDA", "2024-01-01", "2024-12-31", store=tmp_path, fetch=False, as_of=first
    )
    assert then.column("amount").to_pylist() == [0.016, 0.01]


def test_yfinance_is_the_default_for_its_tables_and_serves_no_prices(yahoo):
    for table in ("split", "dividend", "earnings"):
        assert registry.default(table) == "yfinance"
    assert "equity_eod" not in YFinanceHistory().tables


def test_a_day_is_settled_only_once_it_is_over():
    friday_evening = dt.datetime(2026, 10, 16, 20, 0, tzinfo=NY)
    saturday = dt.datetime(2026, 10, 17, 12, 0, tzinfo=NY)
    friday_morning = dt.datetime(2026, 10, 16, 10, 0, tzinfo=NY)
    assert published_through(friday_evening, 0) == D(2026, 10, 16)
    assert published_through(saturday, 0) == D(2026, 10, 16)
    assert published_through(friday_morning, 0) == D(2026, 10, 15)
    # Earnings wait three more business days for the reported EPS.
    assert published_through(friday_evening, 3) == D(2026, 10, 13)

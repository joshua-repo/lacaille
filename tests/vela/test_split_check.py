"""`split_check`: antlia's split table when it answers, prices only when it cannot."""

from __future__ import annotations

import datetime as dt

import pyarrow as pa
import pytest

from antlia import history
from antlia.auth.errors import MissingExtra
from antlia.history.errors import IngestFailed, NotCovered
from vela.data.guards import PRICES_ONLY, SPLIT_TABLE
from vela.data.market import split_check


def answer(monkeypatch, result):
    calls = []

    def splits(symbol, start, end, **kw):
        calls.append(kw)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(history, "splits", splits)
    return calls


def test_the_table_answers(monkeypatch):
    table = pa.table(
        {
            "date": [dt.date(2024, 6, 10)],
            "symbol": ["NVDA"],
            "ratio": [10.0],
        }
    )
    calls = answer(monkeypatch, table)
    as_of = dt.datetime(2026, 10, 1, tzinfo=dt.UTC)
    check = split_check("NVDA", "2024-01-02", "2024-12-31", fetch=False, as_of=as_of)
    assert check.checked_with == SPLIT_TABLE
    assert check.splits == ((dt.date(2024, 6, 10), 10.0),)
    # The run's own fetch policy and pin, not a fetch of its own.
    assert calls == [{"store": None, "fetch": False, "as_of": as_of}]


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (NotCovered("split", "NVDA", [], "yfinance"), "antlia history fill split NVDA"),
        (IngestFailed("yfinance", "Yahoo answered nothing"), "IngestFailed"),
        (MissingExtra("yfinance", "yfinance", "yfinance"), "MissingExtra"),
    ],
)
def test_no_table_falls_back_to_prices_and_says_why(monkeypatch, error, said):
    answer(monkeypatch, error)
    check = split_check("NVDA", "2024-01-02", "2024-12-31")
    assert check.checked_with == PRICES_ONLY and said in (check.reason or "")


def test_a_bug_is_not_a_fallback(monkeypatch):
    answer(monkeypatch, KeyError("ratio"))
    with pytest.raises(KeyError):
        split_check("NVDA", "2024-01-02", "2024-12-31")

"""Research > Data's tables: the latest rows by default, a search, never a fetch."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pyarrow as pa
import pytest

from antlia import history
from antlia.history.types import Window
from pictor import browse

D = dt.date


def holding(table, symbol, end, written):
    return SimpleNamespace(
        table=table, symbol=symbol, held=(Window(D(2026, 1, 2), end),),
        last_write=dt.datetime(2026, 10, written, tzinfo=dt.UTC),
    )


def chain(day, spot_strikes, expirations):
    rows = [
        {"date": day, "symbol": "AAPL", "expiration": e, "strike": float(k), "right": r,
         "bid": 1.0, "ask": 1.2, "close": 1.1, "volume": 3, "open": 1.0, "high": 1.3, "low": 0.9}
        for e in expirations for k in spot_strikes for r in ("C", "P")
    ]
    return pa.Table.from_pylist(rows)


@pytest.fixture
def store(monkeypatch):
    """A fake antlia: two eq symbols (MSFT written last), one option symbol."""
    calls = []
    holdings = [
        holding("equity_eod", "AAPL", D(2026, 7, 17), 1),
        holding("equity_eod", "MSFT", D(2026, 7, 16), 9),
        holding("option_eod", "AAPL", D(2026, 7, 17), 5),
    ]
    day = D(2026, 7, 17)
    options = chain(day, range(150, 260, 5), [D(2026, 7, 10), D(2026, 7, 24), D(2026, 8, 21)])

    def fake_browse(table, symbol, start, end, **kw):
        calls.append((table, symbol, start, end, kw))
        if table == "equity_eod":
            bars = [{"date": end - dt.timedelta(days=i), "symbol": symbol, "open": 1.0, "high": 1.0,
                     "low": 1.0, "close": 201.0, "volume": 10} for i in range(30)]
            bars = [b for b in bars if start <= b["date"] <= end]
            return pa.Table.from_pylist(bars[: kw.get("limit")] if kw.get("limit") else bars)
        rows = options.filter(pa.compute.and_(
            pa.compute.greater_equal(options["date"], pa.scalar(start)),
            pa.compute.less_equal(options["date"], pa.scalar(end))))
        if kw.get("right"):
            rows = rows.filter(pa.compute.equal(rows["right"], kw["right"]))
        return rows.slice(0, kw["limit"]) if kw.get("limit") else rows

    monkeypatch.setattr(history, "holdings", lambda store=None: holdings)
    monkeypatch.setattr(history, "browse", lambda *a, store=None, **kw: fake_browse(*a, **kw))
    return calls


def test_eq_defaults_to_the_latest_written_symbol_and_its_last_sessions(store):
    answer = browse.eq_rows()
    assert answer["default"] and answer["query"]["symbol"] == "MSFT"
    assert answer["query"]["end"] == "2026-07-16" and len(answer["rows"]) == browse.EQ_SESSIONS


def test_an_eq_search_is_capped_and_says_so(store):
    answer = browse.eq_rows("aapl", "2020-01-01", "2026-07-17")
    assert answer["query"]["symbol"] == "AAPL" and not answer["default"]
    assert len(answer["rows"]) <= browse.MAX_ROWS


def test_options_default_to_the_nearest_expiration_around_the_close(store):
    answer = browse.option_rows()
    q = answer["query"]
    # The 07-10 expiration is past on 07-17; 07-24 is the nearest on or after.
    assert (q["symbol"], q["date"], q["expiration"]) == ("AAPL", "2026-07-17", "2026-07-24")
    strikes = sorted({r["strike"] for r in answer["rows"]})
    assert len(strikes) == browse.OPTION_STRIKES and min(strikes) <= 201 <= max(strikes)
    assert {r["right"] for r in answer["rows"]} == {"C", "P"}
    assert answer["rows"][0]["dte"] == 7 and answer["rows"][0]["mid"] == pytest.approx(1.1)


def test_an_option_search_returns_every_expiration_that_matches(store):
    answer = browse.option_rows("AAPL", "2026-07-17", right="P")
    assert not answer["small"]
    assert {r["expiration"] for r in answer["rows"]} == {"2026-07-10", "2026-07-24", "2026-08-21"}
    assert {r["right"] for r in answer["rows"]} == {"P"}


def test_no_quote_means_no_mid(store):
    rows = browse._with_mid_and_dte([
        {"date": D(2026, 7, 17), "expiration": D(2026, 7, 24), "bid": 0.0, "ask": 0.01},
    ])
    assert rows[0]["mid"] is None


def test_nothing_held_is_an_empty_answer(monkeypatch):
    monkeypatch.setattr(history, "holdings", lambda store=None: [])
    assert browse.eq_rows()["rows"] == [] and browse.option_rows()["rows"] == []

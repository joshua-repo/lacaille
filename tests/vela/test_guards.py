"""The judgements antlia leaves to us: splits, and the post-close quote."""

from __future__ import annotations

import datetime as dt

import pytest

from tests.vela.conftest import bar, chain
from vela.data.guards import (
    PRICES_ONLY,
    SPLIT_TABLE,
    CorporateActionCheck,
    CorporateActionSuspected,
    check_corporate_actions,
    quote_divergence,
)
from vela.data.snapshot import SpotBar

DAY0, DAY1 = dt.date(2026, 1, 2), dt.date(2026, 1, 5)
EXPIRY = dt.date(2026, 2, 20)


def series(closes: list[float]) -> list[SpotBar]:
    start = dt.date(2026, 1, 2)
    return [bar(start + dt.timedelta(days=i), c) for i, c in enumerate(closes)]


def test_quiet_series_passes() -> None:
    assert check_corporate_actions(series([100, 101, 99, 103, 98])) == []


def test_ten_to_one_split_is_refused_and_named() -> None:
    with pytest.raises(CorporateActionSuspected) as excinfo:
        check_corporate_actions(series([1208.88, 121.79, 120.91]))
    assert "10:1 split" in str(excinfo.value)


def test_reverse_split_is_caught_too() -> None:
    with pytest.raises(CorporateActionSuspected) as excinfo:
        check_corporate_actions(series([2.0, 20.0, 19.5]))
    assert "1:10 split" in str(excinfo.value)


def test_a_real_crash_still_halts_but_is_described_differently() -> None:
    """A 40% drop is not a split; the guard still stops, and says so."""
    findings = check_corporate_actions(series([100.0, 60.0]), raises=False)
    assert len(findings) == 1
    assert "no common split ratio" in findings[0].detail


def test_raises_false_reports_instead_of_stopping() -> None:
    findings = check_corporate_actions(series([1208.88, 121.79]), raises=False)
    assert [f.kind for f in findings] == ["corporate_action"]


def test_strike_grid_confirms_a_split() -> None:
    """A split adjusts the contracts; the whole grid rescales with the price."""
    before = chain(DAY0, {EXPIRY: [(1000.0, "P", 1.0, 1.2), (1200.0, "P", 1.0, 1.2)]})
    after = chain(DAY1, {EXPIRY: [(100.0, "P", 1.0, 1.2), (120.0, "P", 1.0, 1.2)]})
    findings = check_corporate_actions(
        [bar(DAY0, 1208.88), bar(DAY1, 121.79)],
        chains={DAY0: before, DAY1: after},
        raises=False,
    )
    assert "strike grid rescaled with it" in findings[0].detail


def test_strike_grid_exonerates_a_crash() -> None:
    """Price collapsed, contracts did not -- that is a market move."""
    grid = [(100.0, "P", 1.0, 1.2), (120.0, "P", 1.0, 1.2)]
    findings = check_corporate_actions(
        [bar(DAY0, 100.0), bar(DAY1, 60.0)],
        chains={DAY0: chain(DAY0, {EXPIRY: grid}), DAY1: chain(DAY1, {EXPIRY: grid})},
        raises=False,
    )
    assert "did NOT rescale" in findings[0].detail
    assert "real market move" in findings[0].detail


def test_quote_divergence_flags_only_the_outliers() -> None:
    bars = [
        bar(DAY0, 100.0, bid=99.99, ask=100.01),  # ordinary session
        bar(DAY1, 100.0, bid=104.0, ask=104.1),  # post-close reaction
    ]
    findings = quote_divergence(bars)
    assert [f.date for f in findings] == [DAY1]
    assert "+4.05%" in findings[0].detail


# -- antlia's split table (Decision 29) ---------------------------------------


def day(i: int) -> dt.date:
    return dt.date(2026, 1, 2) + dt.timedelta(days=i)


def test_a_recorded_split_too_small_for_the_heuristic_is_still_refused():
    # 5:4 moves price 20%: under the 30% threshold, invisible from prices alone.
    prices = series([100.0, 80.0, 81.0])
    assert check_corporate_actions(prices, raises=False) == []
    with pytest.raises(CorporateActionSuspected, match="records a 1.25:1 split"):
        check_corporate_actions(prices, splits=[(day(1), 1.25)])


def test_a_spin_off_is_named_as_one():
    (finding,) = check_corporate_actions(
        series([100.0, 78.0]), splits=[(day(1), 1.281)], raises=False
    )
    assert finding.kind == "split" and "likely a spin-off" in finding.detail


def test_a_split_only_crosses_the_window_after_its_first_session():
    prices = series([121.0, 122.0, 120.0])
    # On the first session every price is already post-split; outside, irrelevant.
    known = [(day(0), 10.0), (day(-30), 4.0), (day(10), 2.0)]
    assert check_corporate_actions(prices, splits=known, raises=False) == []


def test_a_jump_the_table_explains_is_one_finding_not_two():
    findings = check_corporate_actions(
        series([1208.88, 121.79, 120.91]), splits=[(day(1), 10.0)], raises=False
    )
    assert [(f.kind, f.date) for f in findings] == [("split", day(1))]


def test_a_jump_the_table_does_not_explain_is_still_refused():
    with pytest.raises(CorporateActionSuspected, match="records nothing on this date"):
        check_corporate_actions(series([100.0, 60.0]), splits=[])


def test_the_check_says_what_it_rested_on():
    table = CorporateActionCheck(SPLIT_TABLE, splits=((day(1), 10.0),))
    assert str(table) == "split table (2026-01-03 10:1)"
    assert table.to_json() == {
        "checked_with": "split table",
        "reason": None,
        "splits": [{"date": "2026-01-03", "ratio": 10.0}],
    }
    assert str(CorporateActionCheck(SPLIT_TABLE)) == "split table (none recorded)"
    assert str(CorporateActionCheck(PRICES_ONLY, reason="not filled")) == "prices only: not filled"

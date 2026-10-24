"""Strategies built from parts (Decision 30): structures, exits, pacing, the build check."""

from __future__ import annotations

import datetime as dt

import pytest

from tests.vela import synthetic
from tests.vela.test_vertical import ENTRY, EXPIRY, one_entry_market
from vela.engine.loop import BacktestEngine
from vela.execution.fill import MID, FillModel
from vela.risk.margin import MaxLossMargin, UnboundedRisk
from vela.risk.sizing import FixedRisk, FixedUnits
from vela.strategy.built import Built
from vela.strategy.exits import StopLoss, TakeProfit, TimeExit
from vela.strategy.gate import IVRank
from vela.strategy.pacing import Pacing
from vela.strategy.structure import Expiry, Single, Vertical


def built(structure, *exits, **kw):
    return Built(structure=structure, expiry=Expiry((30, 60)), exits=exits, tag="b", **kw)


def run(strategy, path):
    engine = BacktestEngine(fill=MID, margin=MaxLossMargin(), sizing=FixedUnits(1))
    return engine.run(one_entry_market(path), strategy)


# -- structures -----------------------------------------------------------------


def test_a_long_call_is_one_leg_struck_at_its_moneyness():
    strategy = built(Single("C", +1, 1.05))
    result = run(strategy, {ENTRY: 100.0, ENTRY + dt.timedelta(days=1): 100.0})
    (position,) = result.open_at_end
    (leg,) = position.legs
    assert (leg.contract.right, leg.contract.strike, leg.quantity) == ("C", 105.0, 1)
    assert position.max_loss == pytest.approx(-position.entry_cash)  # it risks its premium


def test_a_long_call_held_to_expiry_pays_its_intrinsic_less_its_premium():
    path = {ENTRY: 100.0, EXPIRY: 112.0}
    (trade,) = run(built(Single("C", +1, 1.05)), path).trades
    # Bought the 105 call at the mid; settled at 112: 7 of intrinsic, x100.
    assert trade.reason == "expiration"
    assert trade.pnl == pytest.approx(700.0 + trade.entry_cash)


def test_a_short_put_is_allowed_and_a_short_call_is_refused_by_margin():
    path = {ENTRY: 100.0, ENTRY + dt.timedelta(days=1): 100.0}
    (position,) = run(built(Single("P", -1, 0.95)), path).open_at_end
    assert position.legs[0].quantity == -1 and position.max_loss < float("inf")
    with pytest.raises(UnboundedRisk):
        run(built(Single("C", -1, 1.05)), path)


def test_the_vertical_part_picks_what_the_spread_always_picked():
    from tests.vela.test_vertical import full_chain

    legs = Vertical("P", 0.95, 5.0).legs(full_chain(ENTRY, 100.0), 100.0, "TEST", EXPIRY)
    assert legs is not None
    assert [(leg.contract.strike, leg.ratio) for leg in legs] == [(95.0, -1), (90.0, 1)]


@pytest.mark.parametrize(
    ("structure", "unbounded"),
    [
        (Single("C", +1, 1.0), (False, True)),
        (Single("C", -1, 1.0), (True, False)),
        (Single("P", +1, 1.0), (False, False)),
        (Single("P", -1, 1.0), (False, False)),
        (Vertical("C", 1.0, 5.0), (False, False)),
    ],
)
def test_a_structure_knows_which_extreme_is_infinite(structure, unbounded):
    assert structure.unbounded() == unbounded


def test_bad_parts_are_refused_when_made():
    with pytest.raises(ValueError, match="side"):
        Single("C", 2, 1.0)
    with pytest.raises(ValueError, match="width"):
        Vertical("P", 0.95, 0.0)
    with pytest.raises(ValueError, match="entry_dte"):
        Expiry((45, 30))
    with pytest.raises(ValueError, match="of is one of"):
        TakeProfit(0.5, of="capital")  # type: ignore[arg-type]


# -- the build check --------------------------------------------------------------


def test_a_target_on_an_unbounded_upside_is_refused_when_built():
    # It would never fire, and a run that never takes a profit looks healthy.
    with pytest.raises(ValueError, match="max_profit, which is infinite"):
        built(Single("C", +1, 1.05), TakeProfit(1.0, of="max_profit"))
    built(Single("C", +1, 1.05), TakeProfit(1.0, of="premium"))  # the one that can fire


def test_a_stop_on_an_unbounded_downside_is_refused_when_built():
    with pytest.raises(ValueError, match="max_loss, which is infinite"):
        built(Single("C", -1, 1.05), StopLoss(0.5, of="max_loss"))


# -- exits ----------------------------------------------------------------------


def test_a_long_call_takes_profit_on_its_premium():
    # 105 call bought around 2.4 at the mid; at 110 it is worth ~6.5: +100% fires.
    path = {ENTRY: 100.0, ENTRY + dt.timedelta(days=1): 110.0, ENTRY + dt.timedelta(days=2): 110.0}
    (trade, *_) = run(built(Single("C", +1, 1.05), TakeProfit(1.0, of="premium")), path).trades
    assert trade.reason == "take_profit" and trade.pnl >= -trade.entry_cash


def test_the_first_rule_to_fire_wins():
    path = {ENTRY: 100.0, ENTRY + dt.timedelta(days=1): 100.0, ENTRY + dt.timedelta(days=2): 100.0}
    strategy = built(Single("P", +1, 1.0), TimeExit(999), TakeProfit(0.0, of="premium"))
    (trade, *_) = run(strategy, path).trades
    assert trade.reason == "time_exit"


def test_pacing_spaces_entries_and_caps_the_book():
    path = {ENTRY + dt.timedelta(days=i): 100.0 for i in range(12)}
    many = run(built(Single("P", +1, 1.0), pacing=Pacing(max_concurrent=5, spacing=3)), path)
    opened = sorted(p.opened_on for p in many.open_at_end)
    assert all((b - a).days >= 3 for a, b in zip(opened, opened[1:], strict=False))
    capped = run(built(Single("P", +1, 1.0), pacing=Pacing(max_concurrent=2)), path)
    assert len(capped.open_at_end) == 2


def test_the_name_says_what_it_is():
    assert built(Single("C", +1, 1.05)).name == "Single(long C 1.05x)"
    gated = built(Vertical("P", 0.95, 5.0), gate=IVRank(minimum=0.5))
    assert gated.name == "Vertical(P 0.95x w5) IVRank(>=0.5)"


# -- end to end ------------------------------------------------------------------


def test_a_long_call_runs_through_the_synthetic_market():
    market = synthetic.market()
    strategy = Built(
        structure=Single("C", +1, 1.0),
        expiry=Expiry((30, 45)),
        exits=(TakeProfit(1.0, of="premium"), StopLoss(0.5, of="premium"), TimeExit(7)),
        pacing=Pacing(max_concurrent=3, spacing=7),
        tag="call",
    )
    engine = BacktestEngine(
        fill=FillModel(0.5, 0.65),
        margin=MaxLossMargin(),
        sizing=FixedRisk(1000.0),
        initial_cash=100_000.0,
    )
    result = engine.run(market, strategy)
    reasons = {t.reason for t in result.trades}
    assert result.trades and {"take_profit", "stop_loss"} <= reasons
    # A long option never loses more than it cost (plus its exit costs).
    assert all(t.pnl >= t.entry_cash - t.costs.total - 1e-6 for t in result.trades)

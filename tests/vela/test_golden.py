"""Golden runs: strategy output must not move when the strategy layer is refactored.

Each case runs a strategy over `tests.vela.synthetic`'s market and compares
`trades.csv` and `equity.csv`, byte for byte, with the files committed under
`tests/vela/golden/<case>/`. They were written by the code *before* the
component refactor (Decision 30), so a match is the proof that the refactor
changed no decision, price or date.

Regenerate only for a deliberate behaviour change, never to make a refactor
pass: `VELA_GOLDEN_WRITE=1 uv run pytest tests/vela/test_golden.py`.
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from tests.vela import synthetic
from vela.engine.loop import BacktestEngine
from vela.execution.fill import FillModel
from vela.risk.margin import MaxLossMargin
from vela.risk.sizing import FixedRisk
from vela.run.artifacts import write_run
from vela.strategy.gate import AlwaysOpen, IVRank
from vela.strategy.vertical import VerticalSpread

GOLDEN = Path(__file__).parent / "golden"
WRITE = os.environ.get("VELA_GOLDEN_WRITE") == "1"


def engine(**kw):
    base = BacktestEngine(
        fill=FillModel(0.5, 0.65),
        margin=MaxLossMargin(),
        sizing=FixedRisk(1000.0),
        initial_cash=100_000.0,
        cash_rate=0.04,
    )
    return replace(base, **kw)


def vertical(right="P", moneyness=0.95, gate=None, **kw):
    return VerticalSpread(
        right=right,
        moneyness=moneyness,
        width=kw.pop("width", 5.0),
        entry_dte=kw.pop("entry_dte", (30, 45)),
        take_profit=kw.pop("take_profit", 0.5),
        stop_loss=kw.pop("stop_loss", 0.5),
        exit_dte=kw.pop("exit_dte", 7),
        gate=gate or AlwaysOpen(),
        max_concurrent=kw.pop("max_concurrent", 3),
        min_days_between_entries=kw.pop("spacing", 7),
        tag="vertical",
        **kw,
    )


CASES = {
    "put-credit": lambda: (vertical(), engine()),
    "put-credit-gated": lambda: (
        vertical(gate=IVRank(minimum=0.5, lookback=60, warmup=10)),
        engine(),
    ),
    "call-debit": lambda: (vertical(right="C", moneyness=1.03), engine()),
    "put-credit-intraday": lambda: (vertical(), engine(intraday_stop=True)),
    "put-credit-blackout": lambda: (vertical(), engine(blackout=0.01)),
    "put-credit-hold": lambda: (
        vertical(take_profit=9.0, stop_loss=9.0, exit_dte=None, max_concurrent=1),
        engine(),
    ),
}


@pytest.fixture(scope="module")
def market():
    return synthetic.market()


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_strategy_layer_reproduces_its_golden_run(case, market, tmp_path):
    strategy, eng = CASES[case]()
    result = eng.run(market, strategy)
    out = write_run(result, tmp_path, market=market, engine=eng, strategy=strategy)
    folder = GOLDEN / case
    for name in ("trades.csv", "equity.csv"):
        produced = (out / name).read_bytes()
        if WRITE:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(produced)
            continue
        assert produced == (folder / name).read_bytes(), f"{case}/{name} moved"
    assert result.trades, f"{case} made no trade: the golden run would prove nothing"

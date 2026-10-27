"""Combos (Decision 32): axes from lists, a split cut from one run, every cell written."""

from __future__ import annotations

import copy
import datetime as dt
import json
from typing import Any

import pytest

from tests.vela import synthetic
from tests.vela.test_golden import engine
from tests.vela.test_spec import VERTICAL
from vela.data.market import MarketView
from vela.run import studies
from vela.run.combo import run_combo
from vela.run.spec import MAX_CELLS, SpecError, axes, parse, parse_combo
from vela.strategy.structure import Vertical

BOUNDARY = "2025-06-30"


def grid(**changes: Any) -> dict[str, Any]:
    raw = copy.deepcopy(VERTICAL)
    raw["structure"]["moneyness"] = [0.9, 0.95]
    raw["exit"][0]["at"] = [0.5, 0.75]
    raw["split"] = {"in_sample_end": BOUNDARY}
    for section, value in changes.items():
        raw[section] = value
    return raw


# -- the grid -------------------------------------------------------------------


def test_lists_are_axes_and_the_cells_are_their_product():
    combo = parse_combo(grid())
    assert combo.axes == {"structure.moneyness": [0.9, 0.95], "exit[0].at": [0.5, 0.75]}
    assert [c.n for c in combo.cells] == [0, 1, 2, 3]
    assert combo.cells[1].values == {"structure.moneyness": 0.9, "exit[0].at": 0.75}
    assert combo.cells[3].spec.structure == Vertical("P", 0.95, 5.0)
    assert combo.split_at == dt.date(2025, 6, 30)


def test_a_file_with_no_list_is_not_a_combo():
    assert axes(VERTICAL) == {}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"data": {**VERTICAL["data"], "symbol": ["SYN", "XYZ"]}}, "data.symbol is a list"),
        ({"pricing": {"rate": [0.03, 0.04]}}, "pricing.rate is a list"),
        ({"split": None}, "a combo needs \\[split\\]"),
    ],
)
def test_what_a_combo_may_not_vary(change, message):
    raw = grid()
    for section, value in change.items():
        if value is None:
            raw.pop(section)
        else:
            raw[section] = value
    with pytest.raises(SpecError, match=message):
        parse_combo(raw)


def test_a_grid_nobody_meant_is_refused():
    raw = grid()
    raw["structure"]["moneyness"] = [0.8 + i / 1000 for i in range(MAX_CELLS)]
    with pytest.raises(SpecError, match="more than 500"):
        parse_combo(raw)


def test_one_cell_that_cannot_run_stops_the_lot_before_any_data_loads():
    raw = grid(structure={"type": "single", "right": "C", "side": "long", "moneyness": [1.0, 1.05]})
    raw["exit"] = [{"type": "take_profit", "at": 1.0, "of": ["premium", "max_profit"]}]
    with pytest.raises(SpecError, match="cell 1 .* could never fire"):
        parse_combo(raw)


def test_a_split_must_fall_inside_the_window():
    raw = copy.deepcopy(VERTICAL)
    raw["split"] = {"in_sample_end": "2026-01-01"}
    with pytest.raises(SpecError, match="must fall inside"):
        parse(raw)


# -- the split ---------------------------------------------------------------------


def truncated(market: MarketView, last: dt.date) -> MarketView:
    days = [d for d in market.sessions if d <= last]
    return MarketView(
        symbol=market.symbol,
        sessions=days,
        _bars={d: market._bars[d] for d in days},
        _chains={d: market._chains[d] for d in days},
        _enricher=market._enricher,
    )


def test_the_in_sample_half_is_the_run_an_in_sample_window_would_give():
    # The engine is causal: every decision before the boundary is the same
    # whether the data runs on past it or not. So cutting one run loses nothing
    # and leaks nothing -- the out-of-sample half simply starts warm.
    market = synthetic.market()
    boundary = dt.date.fromisoformat(BOUNDARY)
    spec = parse(
        {**VERTICAL, "gate": {"type": "iv_rank", "minimum": 0.5, "lookback": 60, "warmup": 10}}
    )
    whole = studies.run(market, engine(), spec)
    short = studies.run(truncated(market, boundary), engine(), spec)

    def entries(positions):
        return sorted(
            (p.opened_on, tuple((leg.contract, leg.quantity) for leg in p.legs)) for p in positions
        )

    in_sample = [t for t in whole.trades if t.opened_on <= boundary]
    assert entries(in_sample) == entries([*short.trades, *short.open_at_end])
    cut = studies.split(whole, boundary, 0.04)
    assert cut.in_sample.trades.n == len(in_sample)
    assert cut.in_sample.trades.n + cut.out_of_sample.trades.n == len(whole.trades)


# -- running ------------------------------------------------------------------------


def test_every_cell_is_written_with_its_values_and_its_halves(tmp_path):
    raw = grid(gate={"type": "iv_rank", "minimum": [0.3, 0.6], "lookback": 60, "warmup": 10})
    combo = parse_combo(raw, path="grid.toml")
    lines: list[str] = []
    market = synthetic.market()
    folder = run_combo(combo, market, out=tmp_path, say=lines.append)
    assert folder is not None and folder.parent == tmp_path / "syn"
    record = json.loads((folder / "combo.json").read_text())
    assert record["count"] == 8 == len(record["cells"])
    assert record["split"] == {"in_sample_end": BOUNDARY}
    for cell in record["cells"]:
        summary = json.loads((folder / cell["folder"] / "summary.json").read_text())
        assert summary["cell"]["n"] == cell["n"]
        assert set(summary["split"]) == {"in_sample_end", "in_sample", "out_of_sample"}
        assert "split" in summary["null"]  # gated: the null beside it, cut the same way
        assert (folder / cell["folder"] / "trades.csv").exists()
    rows = [line for line in lines if line.strip()[:1].isdigit() and "n=" in line]
    assert [int(r.split()[0]) for r in rows] == list(range(8))  # cell order, never result order
    assert any("8 cells ran" in line for line in lines)


def test_a_cell_with_no_trade_says_why(tmp_path):
    raw = grid()
    raw["book"] = {"risk": 1.0}  # too small for any unit
    lines: list[str] = []
    run_combo(parse_combo(raw), synthetic.market(), out=None, say=lines.append)
    assert any("all declined: sizing declined" in line for line in lines)


def test_a_combo_from_the_command_line_refuses_missing_data(tmp_path, capsys):
    from tests.vela.test_spec import _toml
    from vela.run.cli import main

    raw = copy.deepcopy(VERTICAL)
    raw["data"]["symbol"] = "NOSUCHTICKER"
    text = _toml(raw).replace("moneyness = 0.95", "moneyness = [0.9, 0.95]")
    text += f'[split]\nin_sample_end = "{BOUNDARY}"\n'
    file = tmp_path / "grid.toml"
    file.write_text(text)
    assert main([str(file), "--out", str(tmp_path / "runs")]) == 3
    assert "NOSUCHTICKER" in capsys.readouterr().err

"""Run every cell of a combo against one load of the data (vela Decision 32).

    vela config/long-call-grid.toml      # a strategy file with lists in it

Rules that are the point, not polish:

- **The data is loaded once**, and every cell runs against that one
  `MarketView`: one `DataVersion` for the whole combo, and a grid of hundreds
  costs the engine's time, not hundreds of loads.
- **Every cell is written**, the losers and the empty ones too. A combo that
  keeps only its best cell is a record of p-hacking.
- **Nothing picks a winner.** The table is in cell order, never result order;
  it says how many cells ran, so a reader can weigh the best one's t against
  the number of tries; a gated cell's null sits beside it.
- **The split is mandatory**, and cut from one continuous run per cell
  (`studies.split`). Choose in-sample; look at out-of-sample once.
- A fresh strategy per cell (Decision 24): `spec.strategy()` builds one.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vela.data.market import MarketView
from vela.engine.results import Result
from vela.run import studies
from vela.run.artifacts import _git, _version, new_folder, write_into
from vela.run.spec import Combo
from vela.strategy.gate import AlwaysOpen

SCHEMA = 1


def _money(v: float) -> str:
    return f"{'-' if v < 0 else ''}${abs(v):,.0f}"


def _half(h: studies.Half) -> str:
    t = h.trades
    tstat = "  n/a" if t.n < 2 else f"{t.t_stat:5.2f}"
    return f"n={t.n:<3} {_money(t.total_pnl):>9} t={tstat}"


def _why_empty(result: Result) -> str:
    """A cell with no trade says why: n=0 alone reads like a strategy that never fired,
    when it may be the sizing refusing every unit (a deep call over the risk budget)."""
    if result.trades or not result.declined:
        return ""
    reasons = Counter(d.reason.split(":")[0] for d in result.declined)
    return "   all declined: " + ", ".join(f"{r} x{n}" for r, n in reasons.most_common(2))


def run_combo(
    combo: Combo,
    market: MarketView,
    *,
    out: Path | None,
    envelope: bool = False,
    breakeven: bool = False,
    invocation: dict[str, Any] | None = None,
    say: Callable[[str], None] = print,
) -> Path | None:
    """Every cell, written under one folder; returns it (None with `out=None`)."""
    first = combo.cells[0].spec
    symbol = first.config.symbol
    folder = new_folder(out / symbol.lower(), combo.label) if out is not None else None
    at = combo.split_at

    axes = ", ".join(f"{k} {v}" for k, v in combo.axes.items())
    say(
        f"\n{symbol}  {market.sessions[0]} .. {market.sessions[-1]}  "
        f"in-sample to {at}, out-of-sample after\n  data {market.version}\n"
        f"  {len(combo.cells)} cells over {axes}\n"
    )
    say(f"  {'cell':<5}{'values':<38}{'in-sample':<30}{'out-of-sample':<30}null in-sample")

    rows = []
    for cell in combo.cells:
        spec = cell.spec
        engine = spec.engine()
        result = studies.run(market, engine, spec)
        null = studies.run(market, engine, spec, AlwaysOpen()) if spec.gated else None
        env = studies.envelope(market, engine, spec) if envelope else None
        brk = studies.breakeven(market, spec) if breakeven else None
        cut = studies.split(result, at, engine.cash_rate)
        null_cut = studies.split(null, at, engine.cash_rate) if null is not None else None
        values = " ".join(f"{k.split('.')[-1]}={v}" for k, v in cell.values.items())
        halves = f"{_half(cut.in_sample):<30}{_half(cut.out_of_sample):<30}"
        beside = _money(null_cut.in_sample.trades.total_pnl) if null_cut else "--"
        say(f"  {cell.n:<5}{values[:37]:<38}{halves}{beside}{_why_empty(result)}")
        if folder is not None:
            write_into(
                folder / "cells" / str(cell.n),
                result,
                market=market,
                engine=engine,
                strategy=spec.strategy(),
                invocation=invocation,
                null=null,
                envelope=env,
                breakeven=brk,
                config={"path": combo.path, "file": spec.raw},
                split_at=at,
                cell={"n": cell.n, "values": cell.values},
            )
        rows.append({"n": cell.n, "values": cell.values, "folder": f"cells/{cell.n}"})

    count = len(combo.cells)
    say(
        f"\n  {count} cells ran. Choose in-sample; the best of {count} is the least "
        "trustworthy number here -- weigh its t against the tries, and its null."
    )
    if folder is None:
        return None
    record = {
        "schema": SCHEMA,
        "label": combo.label,
        "run_at": dt.datetime.now(dt.UTC).isoformat(),
        "git": _git(),
        "config": {"path": combo.path, "file": combo.raw},
        "axes": combo.axes,
        "cells": rows,
        "count": len(combo.cells),
        "split": {"in_sample_end": at.isoformat()},
        "data": {
            "symbol": symbol,
            "version": _version(market.version),
            "corporate_actions": market.corporate_actions.to_json(),
        },
        "invocation": invocation,
    }
    (folder / "combo.json").write_text(json.dumps(record, indent=2, default=str) + "\n")
    say(f"\nartifacts: {folder}")
    return folder

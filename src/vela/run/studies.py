"""The runs that sit beside the main one: the null, the envelope, the break-even.

Each is a function returning data. The CLI prints it and `write_run` writes
it into `summary.json`, so what a terminal showed and what pictor reads are
one computation, not two that could drift.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from typing import Any, Protocol

from vela.data.market import MarketView
from vela.engine.loop import BacktestEngine
from vela.engine.results import EquityPoint, Result, Trade
from vela.metrics.curve import CurveStats, curve_stats
from vela.metrics.trades import TradeStats, trade_stats
from vela.strategy.base import Strategy
from vela.strategy.gate import Gate

#: Haircuts probed for the break-even, in half-spreads crossed per leg.
PROBES = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.75, 1.0)


class Recipe(Protocol):
    """What can build a run: flags (`RunConfig`) or a strategy file (`RunSpec`)."""

    def strategy(self, gate: Gate | None = None) -> Strategy: ...

    def engine(self, **overrides: Any) -> BacktestEngine: ...


def run(
    market: MarketView, engine: BacktestEngine, config: Recipe, gate: Gate | None = None
) -> Result:
    # A fresh strategy per run: a gate carries observation history that must
    # not leak between configurations.
    return engine.run(market, config.strategy(gate))


@dataclass(frozen=True, slots=True)
class Bound:
    n: int
    total_pnl: float


@dataclass(frozen=True, slots=True)
class Envelope:
    """Two runs bracketing the answer EOD data cannot give.

    A stop is path-dependent and a daily bar has no path, so close-only
    marking is optimistic for it. Neither bound is the truth and they must
    never be ranked against each other -- **the width between them is the
    finding**. Narrow means EOD granularity is not what limits this result.
    """

    optimistic: Bound
    pessimistic: Bound

    @property
    def band(self) -> float:
        """Pessimistic minus optimistic. Positive is inverted: stopping earlier helped."""
        return self.pessimistic.total_pnl - self.optimistic.total_pnl

    @property
    def width(self) -> float:
        return abs(self.band) / max(abs(self.optimistic.total_pnl), 1.0)


@dataclass(frozen=True, slots=True)
class Breakeven:
    """The haircut at which this configuration stops making money.

    More informative than the P&L at one assumed haircut, because the
    assumption is what dominates: measured on this strategy, crossing the
    spread cost roughly four times the commission and three times the gross
    edge. The break-even says how good an execution you would need.
    """

    points: tuple[tuple[float, float], ...]
    crossing: float | None


def envelope(market: MarketView, engine: BacktestEngine, config: Recipe) -> Envelope:
    bounds = []
    for eng in (engine, replace(engine, intraday_stop=True)):
        stats = trade_stats(run(market, eng, config).trades)
        bounds.append(Bound(stats.n, stats.total_pnl))
    return Envelope(*bounds)


def breakeven(market: MarketView, config: Recipe) -> Breakeven:
    points = tuple(
        (h, trade_stats(run(market, config.engine(haircut=h), config).trades).total_pnl)
        for h in PROBES
    )
    return Breakeven(points, interpolate_zero(list(points)))


def interpolate_zero(points: list[tuple[float, float]]) -> float | None:
    for (x0, y0), (x1, y1) in zip(points, points[1:], strict=False):
        if y0 > 0 >= y1:
            return x0 + (x1 - x0) * y0 / (y0 - y1)
    return None


@dataclass(frozen=True, slots=True)
class Half:
    trades: TradeStats
    curve: CurveStats | None


@dataclass(frozen=True, slots=True)
class Split:
    """One continuous run, cut at `in_sample_end` (vela Decision 32).

    Trades belong to the half their **entry** falls in: a decision made
    in-sample stays in-sample however late it closes. The curve is cut at the
    boundary, the out-of-sample half measured from the boundary's equity.
    Because the engine is causal the in-sample half is the run an
    in-sample-only window would give, and the out-of-sample half starts warm:
    a gate's history and the open book carry over, with no cold restart.
    """

    in_sample_end: dt.date
    in_sample: Half
    out_of_sample: Half


def split(result: Result, in_sample_end: dt.date, cash_rate: float) -> Split:
    before = [p for p in result.equity if p.date <= in_sample_end]
    after = [p for p in result.equity if p.date > in_sample_end]
    start_after = before[-1].equity if before else result.initial_cash

    def half(trades: list[Trade], points: list[EquityPoint], initial: float) -> Half:
        curve = (
            curve_stats(points, initial=initial, risk_free=cash_rate) if len(points) > 1 else None
        )
        return Half(trade_stats(trades), curve)

    return Split(
        in_sample_end,
        half(
            [t for t in result.trades if t.opened_on <= in_sample_end], before, result.initial_cash
        ),
        half([t for t in result.trades if t.opened_on > in_sample_end], after, start_after),
    )

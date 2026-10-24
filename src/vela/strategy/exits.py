"""When to close: each rule answers "close this position today, and why?".

## Each target is a fraction of a stated extent

`of` names what a fraction is measured against, because the right one
depends on the structure:

- `max_profit` / `max_loss` -- the terminal payoff's own extremes. Right for a
  spread: "take half of the best case", "give up half of the worst". Measuring
  a credit spread's target against capital at risk instead is subtly broken:
  a $5-wide put spread sold for $1.90 ties up $810 and can never make more
  than $190, so "0.5 x risk" asks for $405 and never fires. The first
  real-data run closed all 31 trades on the time exit and looked healthy.
- `premium` -- the cash exchanged at entry. Right where an extreme is
  infinite: a long call's best case is unbounded, so "+100% of what it cost"
  is the target that can fire.

A rule measured against an infinite extent can never fire, which is exactly
the failure above wearing a different coat; `Built` refuses one when the
strategy is assembled.
"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

from vela.book.position import Position
from vela.engine.context import Context

Of = Literal["max_profit", "max_loss", "premium"]
OF: tuple[Of, ...] = ("max_profit", "max_loss", "premium")


def extent(position: Position, of: Of) -> float:
    if of == "max_profit":
        return position.max_profit
    if of == "max_loss":
        return position.max_loss
    return abs(position.entry_cash)


class ExitRule(ABC):
    """One reason to close. The first rule in a strategy's list to fire wins."""

    #: What the rule is measured against, if anything (for the build check).
    of: Of | None = None

    @abstractmethod
    def reason(self, ctx: Context, position: Position, pnl: float) -> str | None:
        """Why to close today, or None. `pnl` is unrealised at the mid."""


def _checked(of: str) -> None:
    if of not in OF:
        raise ValueError(f"of is one of {', '.join(OF)}; got {of!r}")


@dataclass(frozen=True, slots=True)
class TakeProfit(ExitRule):
    at: float
    of: Of = "max_profit"

    def __post_init__(self) -> None:
        _checked(self.of)

    def reason(self, ctx: Context, position: Position, pnl: float) -> str | None:
        target = extent(position, self.of)
        if math.isfinite(target) and target > 0 and pnl >= self.at * target:
            return "take_profit"
        return None


@dataclass(frozen=True, slots=True)
class StopLoss(ExitRule):
    at: float
    of: Of = "max_loss"

    def __post_init__(self) -> None:
        _checked(self.of)

    def reason(self, ctx: Context, position: Position, pnl: float) -> str | None:
        risk = extent(position, self.of)
        if math.isfinite(risk) and risk > 0 and pnl <= -self.at * risk:
            return "stop_loss"
        return None


@dataclass(frozen=True, slots=True)
class TimeExit(ExitRule):
    """Close once the position is `dte` calendar days or fewer from expiry."""

    dte: int

    def reason(self, ctx: Context, position: Position, pnl: float) -> str | None:
        if (position.expiration - ctx.day).days <= self.dte:
            return "time_exit"
        return None

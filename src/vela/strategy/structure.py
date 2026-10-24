"""What a position is made of: the legs, and the expiration they share.

A `Structure` answers one question -- given one expiration's quoted chain and
today's spot, which contracts in which ratios -- and nothing else. When to
enter, how many may be open and when to leave are other parts' business
(`Pacing`, `Gate`, the exit rules), so a new shape is one small class, not a
copy of a strategy.

Each structure also states its **shape**: the signed ratio per right, which is
all that decides whether its terminal payoff is bounded. `Built` reads that at
build time to refuse an exit rule measured against an extreme that does not
exist (a profit target on a long call's unlimited upside would never fire).
"""

from __future__ import annotations

import datetime as dt
from abc import ABC, abstractmethod
from dataclasses import dataclass

import numpy as np

from vela.data.snapshot import ChainSnapshot
from vela.instrument import Contract, Right
from vela.orders import LegOrder


def nearest_strike(chain: ChainSnapshot, want: float, below: float | None = None) -> float | None:
    """The listed strike closest to `want`, optionally strictly below `below`.

    Closest-available rather than exact, because a strike grid is not
    uniform: $2.50 near the money, $5 further out, and a width that lands
    between rungs would otherwise silently decline every entry.
    """
    strikes = chain.strike if below is None else chain.strike[chain.strike < below]
    if not len(strikes):
        return None
    return float(strikes[int(np.argmin(np.abs(strikes - want)))])


@dataclass(frozen=True, slots=True)
class Expiry:
    """Which expiration to open in: the one nearest the middle of `dte`.

    Nearest the middle rather than the nearest available, so a roll does not
    make the sampled maturity sawtooth between the window's edges -- the
    artefact that contaminated the prototype's IV series.
    """

    dte: tuple[int, int]

    def __post_init__(self) -> None:
        lo, hi = self.dte
        if lo > hi:
            raise ValueError(f"entry_dte is empty: {self.dte}")

    def pick(self, chain: ChainSnapshot, day: dt.date) -> dt.date:
        lo, hi = self.dte
        target = (lo + hi) / 2
        return min(chain.expirations(), key=lambda e: abs((e - day).days - target))


class Structure(ABC):
    """The legs of one unit, chosen from one expiration's quoted chain."""

    #: Annotations only: a value here would become the subclasses' dataclass
    #: default and break their field order.
    name: str
    #: The right entry candidates are screened on; None screens both.
    right: Right | None

    @abstractmethod
    def legs(
        self, rung: ChainSnapshot, spot: float, symbol: str, expiry: dt.date
    ) -> tuple[LegOrder, ...] | None:
        """The legs to open, or None when the chain cannot supply them."""

    @abstractmethod
    def shape(self) -> tuple[tuple[Right, int], ...]:
        """`(right, signed ratio)` per leg: all that decides boundedness."""

    def unbounded(self) -> tuple[bool, bool]:
        """`(worst is -inf, best is +inf)`, by the rule `terminal_bounds` uses:
        net short calls lose without bound, net long calls gain without bound."""
        net_calls = sum(ratio for right, ratio in self.shape() if right == "C")
        return net_calls < 0, net_calls > 0


@dataclass(frozen=True, slots=True)
class Single(Structure):
    """One option: long (`side=+1`) or short (`side=-1`), struck at `moneyness` x spot.

    A long call or put risks its premium; a short put risks the strike less
    the premium. A short call's loss is unbounded, and the margin model
    refuses it until full Reg-T exists (Decision 6).
    """

    right: Right
    side: int
    moneyness: float

    def __post_init__(self) -> None:
        if self.side not in (1, -1):
            raise ValueError("side is +1 (long) or -1 (short)")

    @property
    def name(self) -> str:  # type: ignore[override]
        verb = "long" if self.side > 0 else "short"
        return f"Single({verb} {self.right} {self.moneyness:g}x)"

    def legs(
        self, rung: ChainSnapshot, spot: float, symbol: str, expiry: dt.date
    ) -> tuple[LegOrder, ...] | None:
        strike = nearest_strike(rung, self.moneyness * spot)
        if strike is None:
            return None
        return (LegOrder(Contract(symbol, expiry, strike, self.right), self.side),)

    def shape(self) -> tuple[tuple[Right, int], ...]:
        return ((self.right, self.side),)


@dataclass(frozen=True, slots=True)
class Vertical(Structure):
    """Sell the strike nearest `moneyness` x spot, buy the one `width` below it.

    A bull put spread and a bull call spread are this one shape: puts struck
    below spot make it a credit, calls around or above it a debit. Writing
    them as two classes would duplicate every rule to express one difference.
    """

    right: Right
    moneyness: float
    width: float

    def __post_init__(self) -> None:
        if self.width <= 0:
            raise ValueError("width must be positive -- it is the distance between strikes")

    @property
    def name(self) -> str:  # type: ignore[override]
        return f"Vertical({self.right} {self.moneyness:g}x w{self.width:g})"

    def legs(
        self, rung: ChainSnapshot, spot: float, symbol: str, expiry: dt.date
    ) -> tuple[LegOrder, ...] | None:
        short = nearest_strike(rung, self.moneyness * spot)
        if short is None:
            return None
        long = nearest_strike(rung, short - self.width, below=short)
        if long is None:
            return None
        return (
            LegOrder(Contract(symbol, expiry, short, self.right), -1),
            LegOrder(Contract(symbol, expiry, long, self.right), +1),
        )

    def shape(self) -> tuple[tuple[Right, int], ...]:
        return ((self.right, -1), (self.right, +1))

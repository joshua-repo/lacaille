"""Bullish vertical spreads, credit and debit, as one structure.

A bull put spread and a bull call spread are the **same shape**: sell the
higher strike, buy the one `width` below it. Only the right differs -- and
with it whether the structure is a credit (puts, struck below spot) or a debit
(calls, struck around or above it). Writing them as two classes would
duplicate every selection and exit rule to express that one difference.

    puts,  moneyness 0.97  ->  short 97% put,  long 5 lower   -- credit
    calls, moneyness 1.03  ->  short 103% call, long 5 lower  -- debit

## Each exit is a fraction of its own extreme

`take_profit` is a fraction of the structure's **max profit**; `stop_loss` a
fraction of its **max loss**. Both come from the terminal payoff, so both mean
the intuitive thing for a credit and a debit alike: "close once I have taken
half of the best case", "close once I have given up half of the worst".

Measuring both against capital at risk -- the obvious first choice -- is
subtly broken, and the first real-data run proved it. A $5-wide put spread
sold for $1.90 ties up $810 and can never make more than $190, so a
take-profit of "0.5 x risk" asks for $405 and never fires. The backtest ran
clean, closed all 31 trades on the time exit, and reported a profit. Nothing
looked wrong.

## Since Decision 30 this is an assembly, not an implementation

`VerticalSpread(...)` keeps its arguments, its `name` and the parameters a
run records, so `RunConfig`, the CLI and every `summary.json` reader see no
change; inside it is a `Built` of `Vertical`, `Expiry`, `Pacing`, the gate
and three exit rules. The golden runs in `tests/vela/golden/` hold it to the
pre-split behaviour byte for byte.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from vela.engine.context import Context
from vela.instrument import Right
from vela.orders import Order
from vela.strategy.base import Strategy
from vela.strategy.built import Built
from vela.strategy.exits import ExitRule, StopLoss, TakeProfit, TimeExit
from vela.strategy.gate import AlwaysOpen, Gate
from vela.strategy.pacing import Pacing
from vela.strategy.structure import Expiry, Vertical


@dataclass(slots=True)
class VerticalSpread(Strategy):
    """Sell a vertical, hold it to a target, a stop, a time exit or expiry.

    Signal parameters carry **no defaults**. A committed default is a live
    parameter value in shared code, and the moment one exists every run that
    omits it silently agrees to somebody's guess. Only structural knobs -- how
    many may be open, how far apart entries must be -- have them.
    """

    right: Right
    moneyness: float
    width: float
    entry_dte: tuple[int, int]
    take_profit: float
    stop_loss: float
    exit_dte: int | None = None
    #: When to allow an entry at all. The default has no signal -- it is the
    #: null baseline, and a gated variant that does not beat it has shown
    #: nothing. See `vela.strategy.gate`.
    gate: Gate = field(default_factory=AlwaysOpen)
    max_concurrent: int = 1
    min_days_between_entries: int = 0
    tag: str = "vertical"
    name: str = field(default="VerticalSpread", init=False)
    _built: Built | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        exits: list[ExitRule] = [
            TakeProfit(self.take_profit, of="max_profit"),
            StopLoss(self.stop_loss, of="max_loss"),
        ]
        if self.exit_dte is not None:
            exits.append(TimeExit(self.exit_dte))
        self._built = Built(
            structure=Vertical(self.right, self.moneyness, self.width),
            expiry=Expiry(self.entry_dte),
            exits=tuple(exits),
            gate=self.gate,
            pacing=Pacing(self.max_concurrent, self.min_days_between_entries),
            tag=self.tag,
        )
        gate = "" if isinstance(self.gate, AlwaysOpen) else f" {self.gate.name}"
        self.name = f"Vertical({self.right} {self.moneyness:g}x w{self.width:g}{gate})"

    def on_day(self, ctx: Context) -> list[Order]:
        assert self._built is not None
        return self._built.on_day(ctx)

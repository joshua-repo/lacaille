"""A strategy assembled from parts: structure, expiry, pacing, gate, exits.

`Built.on_day` is the skeleton every strategy here shares, in an order that
is load-bearing and was settled before the parts were split out (Decisions
11, 17, 24):

    rewind (an instance reused for a second run resets its pacing)
    -> gate.observe, every session, shut or not -- or its history has holes
    -> exits: each own position, the first rule to fire wins
    -> may enter: never on a stressed re-ask; pacing, counting today's
       closes as freed (closes execute before opens); then gate.is_open
    -> expiry from the quoted candidates -> the structure's legs -> Open

A new shape is a new `Structure`; a new exit is a new `ExitRule`; nothing
here changes for either.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from vela.engine.context import Context
from vela.orders import Close, Open, Order
from vela.strategy.base import Strategy
from vela.strategy.exits import ExitRule
from vela.strategy.gate import AlwaysOpen, Gate
from vela.strategy.pacing import Pacing
from vela.strategy.structure import Expiry, Structure


@dataclass(slots=True)
class Built(Strategy):
    structure: Structure
    expiry: Expiry
    exits: tuple[ExitRule, ...] = ()
    #: When an entry is allowed at all. The default is the null baseline; a
    #: gated variant that does not beat it has shown nothing.
    gate: Gate = field(default_factory=AlwaysOpen)
    pacing: Pacing = field(default_factory=Pacing)
    #: Which positions in the book are this strategy's to manage.
    tag: str = "built"
    name: str = field(default="Built", init=False)

    def __post_init__(self) -> None:
        worst_unbounded, best_unbounded = self.structure.unbounded()
        for rule in self.exits:
            if (rule.of == "max_profit" and best_unbounded) or (
                rule.of == "max_loss" and worst_unbounded
            ):
                raise ValueError(
                    f"{type(rule).__name__} is measured against {rule.of}, which is infinite "
                    f"for {self.structure.name}: it could never fire. Measure it against "
                    "premium instead."
                )
        gate = "" if isinstance(self.gate, AlwaysOpen) else f" {self.gate.name}"
        self.name = f"{self.structure.name}{gate}"

    def on_day(self, ctx: Context) -> list[Order]:
        self.pacing.rewind(ctx.day)
        # Unconditionally, and before anything else: a gate's history has to
        # advance on days it is shut, or its own range is computed from the
        # days it happened to be open.
        self.gate.observe(ctx)

        orders: list[Order] = [*self.closes(ctx)]
        entry = self.entry(ctx) if self.may_enter(ctx, len(orders)) else None
        if entry is not None:
            orders.append(entry)
            self.pacing.entered(ctx.day)
        return orders

    def closes(self, ctx: Context) -> list[Order]:
        out: list[Order] = []
        for position in ctx.book.positions:
            if position.tag != self.tag:
                continue
            pnl = ctx.unrealised_at_mid(position)
            for rule in self.exits:
                reason = rule.reason(ctx, position, pnl)
                if reason is not None:
                    out.append(Close(position.id, reason=reason))
                    break
        return out

    def may_enter(self, ctx: Context, pending_closes: int) -> bool:
        if ctx.stressed:
            # A stressed context is a hypothetical at the session's low. Only a
            # stop is acted on there, so an entry would be silently discarded
            # -- but it would still advance the pacing and skew the spacing
            # rule. Decline explicitly.
            return False
        if not self.pacing.allows(ctx, self.tag, pending_closes):
            return False
        return self.gate.is_open(ctx)

    def entry(self, ctx: Context) -> Open | None:
        candidates = ctx.chain.select(right=self.structure.right, dte=self.expiry.dte, quoted=True)
        if not len(candidates):
            return None
        expiry = self.expiry.pick(candidates, ctx.day)
        rung = candidates.select(expiration=expiry)
        legs = self.structure.legs(rung, ctx.spot.close, ctx.symbol, expiry)
        if legs is None:
            return None
        return Open(legs=legs, tag=self.tag)

"""How often a strategy may enter: how many at once, and how far apart.

Separate from the structure because it has nothing to do with what is
opened, and separate from the gate because it is bookkeeping, not a signal:
"three at most, a week apart" is the same rule for a spread and for a long
call.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from vela.engine.context import Context


@dataclass(slots=True)
class Pacing:
    max_concurrent: int = 1
    #: Calendar days between one entry and the next.
    spacing: int = 0
    _last_entry: dt.date | None = field(default=None, init=False, repr=False)
    _last_day: dt.date | None = field(default=None, init=False, repr=False)

    def rewind(self, day: dt.date) -> None:
        """A day that does not advance means this instance is being reused for
        a second run; the spacing rule would otherwise carry over from the
        last one. A fresh instance per run is the rule -- this makes reuse
        correct rather than quietly wrong (Decision 24). Stress passes share
        the day and so do not trip it."""
        if self._last_day is not None and day < self._last_day:
            self._last_entry = None
        self._last_day = day

    def allows(self, ctx: Context, tag: str, pending_closes: int) -> bool:
        # Closes issued today free their slot today: the engine executes every
        # close before any open, so counting them here matches what happens.
        open_after = len(ctx.book.by_tag(tag)) - pending_closes
        if open_after >= self.max_concurrent:
            return False
        return not (
            self._last_entry is not None and (ctx.day - self._last_entry).days < self.spacing
        )

    def entered(self, day: dt.date) -> None:
        self._last_entry = day

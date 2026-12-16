"""Errors that say which of the three failures happened.

There are exactly three ways a historical read goes wrong, and a consumer
handles each of them differently:

- **The store does not hold it** (`NotCovered`). Nothing is broken. Either
  fetch it, or narrow the window. The error names the missing ranges, so a
  caller does not have to go and work them out.
- **The source will never serve it** (`NotEntitled`). A metered plan, a
  window before the vendor's history begins. Retrying is pointless and a
  fetch loop that cannot tell this from a network blip will retry forever.
- **The fetch failed** (`IngestFailed`). Transient, or a bug. Try again.

All three descend from `HistoryError`, and `NotEntitled` additionally from
`auth`'s `ConnectionFailed`, so a consumer already catching `AuthError` around
its data access keeps catching everything the vendor layer raises.
"""

from __future__ import annotations

from antlia.auth.errors import ConnectionFailed
from antlia.history.types import Window


class HistoryError(Exception):
    """Anything the history layer refuses to do."""


class NotCovered(HistoryError):
    """The store does not hold the requested window, and was told not to fetch."""

    def __init__(
        self,
        table: str,
        symbol: str,
        missing: list[Window],
        source: str,
        fix: str | None = None,
    ) -> None:
        gaps = ", ".join(str(w) for w in missing) or "the whole window"
        if fix is None:
            fix = f"antlia history fill {table} {symbol}"
            if missing:
                # Only offer a runnable command when there are real dates to
                # put in it. A hint with two empty flags is worse than no hint.
                fix += f" --start {missing[0].start} --end {missing[-1].end}"
        super().__init__(
            f"{source}:{table} holds no {symbol} data for {gaps}. "
            f"Pass fetch=True to fill it, or run: {fix}"
        )
        self.table = table
        self.symbol = symbol
        self.missing = missing
        self.source = source


class NotEntitled(ConnectionFailed):
    """The source refused the request outright, and will keep refusing it.

    A plan boundary, not an outage. It subclasses `ConnectionFailed` so the
    existing `except AuthError` in a consumer still catches it, and the ingest
    path treats it as a permanent answer -- recorded in the ledger so the same
    window is never asked for twice.
    """

    def __init__(self, source: str, detail: str, window: Window | None = None) -> None:
        span = f" for {window}" if window else ""
        Exception.__init__(self, f"{source}: not entitled{span} -- {detail}")
        self.source = source
        self.window = window


class IngestFailed(HistoryError):
    """A fetch or a write did not complete. Transient until proven otherwise."""

    def __init__(self, source: str, detail: str) -> None:
        super().__init__(f"{source}: ingest failed -- {detail}")
        self.source = source


class AmbiguousSource(HistoryError):
    """Two or more registered sources serve a table, and the caller named none.

    Nobody wins silently: the chain's order is a default only where it cannot
    be wrong, which is a table with one source. With two, a read that picked
    the first would answer for one vendor while the caller assumed the other.
    """

    def __init__(self, table: str, sources: list[str]) -> None:
        super().__init__(
            f"{table} is served by {', '.join(sources)}; name one with source= (or --source)"
        )
        self.table = table
        self.sources = sources


class CostNotConfirmed(HistoryError):
    """A fill would spend money, and the caller has not confirmed the amount.

    The amount to confirm is the plan's own estimate for exactly the requests
    about to be made, to the cent. A plan that changed after it was priced
    (a wider window, a new universe) has a different total, so a stale
    confirmation fails here rather than paying for something nobody saw.
    """

    def __init__(self, source: str, estimate: float, given: float | None) -> None:
        said = "none was given" if given is None else f"${given:,.2f} was given"
        super().__init__(
            f"{source}: this fill would cost an estimated ${estimate:,.2f}, and {said}. "
            "Run `antlia history plan` first, then fill with "
            f"--confirm-cost {estimate:.2f}"
        )
        self.source = source
        self.estimate = estimate
        self.given = given


class OverBudget(HistoryError):
    """A fill would take total spending at a source past its budget.

    The budget is cumulative: what the store has already been billed there,
    plus this plan's estimate. No budget set means no spending at all. A plan
    over budget is refused whole -- never trimmed to fit.
    """

    def __init__(self, source: str, budget: float | None, spent: float, estimate: float) -> None:
        if budget is None:
            detail = f"no budget is set ([{source}] budget_usd), so nothing may be spent"
        else:
            over = spent + estimate - budget
            detail = (
                f"budget ${budget:,.2f}, already billed ${spent:,.2f}, this plan "
                f"${estimate:,.2f}: ${over:,.2f} over"
            )
        super().__init__(f"{source}: refused, {detail}")
        self.source = source
        self.budget = budget
        self.spent = spent
        self.estimate = estimate


# `NotEntitled` is not a `HistoryError` by inheritance -- it is a connection
# fact, and duplicating the base would make `except HistoryError` catch a
# credential problem. Registered here so `except (HistoryError, NotEntitled)`
# is never the thing a reader has to remember.
__all__ = [
    "AmbiguousSource",
    "CostNotConfirmed",
    "HistoryError",
    "IngestFailed",
    "NotCovered",
    "NotEntitled",
    "OverBudget",
]

"""The spending guard: a priced source is never paid by accident.

Every assertion is a request that is *not* made. The fake charges a fixed
price per request and counts its calls, like `FakeHistory`; the guard is
`ingest.guard`, reached from `run`, `fill` and the CLI alike, and reads are
held to never fetching from a priced source at all.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from antlia import history
from antlia.history import cli, ingest, ledger
from antlia.history.base import Fetched, Scope
from antlia.history.errors import CostNotConfirmed, NotCovered, OverBudget
from antlia.history.types import EQUITY_EOD, Window

from .fakes import FakeHistory

D = dt.date
WEEK = Window(D(2026, 1, 5), D(2026, 1, 9))
PRICE = 1.25


class Priced(FakeHistory):
    """FakeHistory that charges per request and reports what it billed."""

    name = "priced"
    priced = True
    max_span_days = 1

    def __init__(self, *, budget: float | None = 100.0, billed: float = PRICE, **kw):
        super().__init__(**kw)
        self._budget = budget
        self._billed = billed
        self.priced_calls = 0

    def cost(self, table, symbol, window, scope):
        self.priced_calls += 1
        return PRICE

    def budget(self):
        return self._budget

    def fetch(self, table, symbol, window, scope):
        frame = super().fetch(table, symbol, window, scope)
        return Fetched(frame, {"job_id": f"job-{window.start}", "cost_usd": self._billed})


def test_a_free_source_plans_no_cost_and_needs_no_confirmation(tmp_path):
    src = FakeHistory()
    plan = ingest.plan(tmp_path, src, EQUITY_EOD, "AAPL", WEEK)
    assert plan.cost is None
    assert "$" not in str(plan)
    ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK)
    assert src.calls


def test_a_priced_plan_carries_the_estimate_per_request_and_in_total(tmp_path):
    src = Priced()
    plan = ingest.plan(tmp_path, src, EQUITY_EOD, "AAPL", WEEK)
    assert plan.calls == 5
    assert plan.cost == 5 * PRICE
    assert all(r.cost == PRICE for r in plan.requests)
    assert "estimated $6.25" in str(plan)
    assert not src.calls


def test_an_unconfirmed_fill_makes_no_request(tmp_path):
    src = Priced()
    with pytest.raises(CostNotConfirmed, match="--confirm-cost 6.25"):
        ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK)
    assert not src.calls


def test_a_wrong_confirmation_makes_no_request(tmp_path):
    src = Priced()
    with pytest.raises(CostNotConfirmed):
        ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK, confirm_cost=5.00)
    assert not src.calls


def test_the_confirmed_estimate_runs_and_the_bill_lands_in_the_ledger(tmp_path):
    src = Priced()
    report = ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK, confirm_cost=6.25)
    assert report.calls == 5
    assert ledger.spent(tmp_path, "priced") == pytest.approx(5 * PRICE)
    assert all(json.loads(e.detail)["job_id"].startswith("job-") for e in report.entries)


def test_limit_confirms_only_the_requests_it_will_make(tmp_path):
    src = Priced()
    with pytest.raises(CostNotConfirmed, match="--confirm-cost 2.50"):
        ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK, limit=2, confirm_cost=6.25)
    report = ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK, limit=2, confirm_cost=2.50)
    assert report.calls == 2


def test_no_budget_means_nothing_is_spent(tmp_path):
    src = Priced(budget=None)
    with pytest.raises(OverBudget, match="no budget is set"):
        ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK, confirm_cost=6.25)
    assert not src.calls


def test_the_budget_is_cumulative_over_what_was_already_billed(tmp_path):
    # Ten small fills must not add up past the cap: the second week is
    # refused because the first one's bill counts against it.
    src = Priced(budget=10.0)
    ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK, confirm_cost=6.25)
    src.calls.clear()
    nxt = Window(D(2026, 1, 12), D(2026, 1, 16))
    with pytest.raises(OverBudget, match=r"already billed \$6.25"):
        ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", nxt, confirm_cost=6.25)
    assert not src.calls


def test_the_budget_is_checked_before_the_confirmation(tmp_path):
    # A plan that could never run says so even when the number is right.
    src = Priced(budget=1.0)
    with pytest.raises(OverBudget):
        ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK, confirm_cost=6.25)


def test_a_covered_window_needs_no_confirmation(tmp_path):
    src = Priced()
    ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK, confirm_cost=6.25)
    report = ingest.run(tmp_path, src, EQUITY_EOD, "AAPL", WEEK)
    assert report.calls == 0


def test_spent_ignores_details_that_are_not_bills(tmp_path):
    ledger.record(
        tmp_path,
        [
            ledger.Entry("priced", "equity_eod", "AAPL", "", WEEK, 0, ledger.DENIED, "no {"),
            ledger.Entry("priced", "equity_eod", "AAPL", "", WEEK, 0, ledger.EMPTY, '{"x": 1}'),
            ledger.Entry("other", "equity_eod", "AAPL", "", WEEK, 0, ledger.OK, '{"cost_usd": 9}'),
        ],
    )
    assert ledger.spent(tmp_path, "priced") == 0.0


def test_a_read_never_fetches_from_a_priced_source(tmp_path):
    # C1: reads fill their own gaps by default. Not from a source that bills.
    src = Priced()
    history.register("priced", src, first=True)
    with pytest.raises(NotCovered, match="--confirm-cost"):
        history.equity_eod("AAPL", WEEK.start, WEEK.end, source="priced", fetch=True)
    assert not src.calls


def test_a_read_after_a_confirmed_fill_returns_the_rows(tmp_path):
    src = Priced()
    history.register("priced", src, first=True)
    history.fill("equity_eod", "AAPL", WEEK.start, WEEK.end, source="priced", confirm_cost=6.25)
    rows = history.equity_eod("AAPL", WEEK.start, WEEK.end, source="priced")
    assert rows.num_rows == 5


def test_the_cli_refuses_an_unconfirmed_fill_and_says_how(tmp_path, capsys):
    src = Priced()
    history.register("priced", src, first=True)
    args = ["--source", "priced", "fill", "equity_eod", "AAPL"]
    args += ["--start", "2026-01-05", "--end", "2026-01-09"]
    assert cli.main(args) == 1
    assert "--confirm-cost 6.25" in capsys.readouterr().out
    assert not src.calls
    assert cli.main([*args, "--confirm-cost", "6.25"]) == 0
    assert len(src.calls) == 5


def test_the_cli_plan_prints_the_estimate_and_the_budget(tmp_path, capsys):
    history.register("priced", Priced(budget=25.0), first=True)
    argv = ["--source", "priced", "plan", "equity_eod", "AAPL"]
    assert cli.main([*argv, "--start", "2026-01-05", "--end", "2026-01-09"]) == 0
    out = capsys.readouterr().out
    assert "estimated $6.25" in out
    assert "budget $25.00; already billed $0.00" in out
    assert "--confirm-cost 6.25" in out


def test_scope_is_unused_here_but_part_of_the_cost_signature():
    # A source prices one request: table, symbol, window and scope, the same
    # four things `fetch` is given.
    assert Priced().cost("equity_eod", "AAPL", WEEK, Scope()) == PRICE

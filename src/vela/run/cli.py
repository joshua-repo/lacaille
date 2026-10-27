"""`vela` -- run one backtest from the command line.

    vela SYMBOL --start 2020-01-02 --end 2020-12-31
    vela SYMBOL --start ... --end ... --iv-rank 0.5 --breakeven
    vela config/long-call.toml [--envelope] [--breakeven] [--as-of ...]

Two ways in, one way through. The flags describe a vertical spread, as they
always have (pictor's jobs and `pictor post` depend on them); a `.toml` file
describes any strategy the components can build (`vela.run.spec`). The
suffix decides, not a subcommand -- `vela run` would read as the ticker RUN.

The layering rule holds here: this imports the rest of vela, and nothing in
vela imports it. A runner is a consumer of the engine.

**It refuses rather than guesses.** A symbol whose data is not cached does not
silently fetch an hour of vendor requests inside a backtest -- it stops and
prints the exact `antlia history` commands to run first. Warming a cache is a
batch job, and one that costs money on a metered plan.

Two defaults are opinionated, for reasons the project has measured:

- **A gated run also runs its null.** A gate that does not beat always-entering
  has demonstrated nothing, and printing only the gated number invites the
  opposite conclusion.
- **Costs are not zero.** The fill model crosses half a half-spread and charges
  a commission unless told otherwise; `--haircut 0` is a diagnostic.

Every default comes from `vela.run.config.RunConfig`, so a run assembled any
other way -- a combo cell, a test -- is the same run this command would make.

**Exit codes say what to do next**, so a driver running many of these can act
without parsing stderr:

    0  ran
    1  crashed -- a bug, with its traceback; never reported as missing data
    2  usage error (argparse)
    3  data missing: the store does not hold or cannot vouch for the window.
       Warm the cache, then re-run
    4  refused: a corporate action inside the window. Change the window
    5  denied: the vendor will never serve this window. Change the window
    6  fetch failed (only with --fetch). Transient; retry
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import math
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from antlia import eventlog
from vela.data.guards import CorporateActionSuspected
from vela.data.market import MarketView, data_failure
from vela.engine.results import Result
from vela.metrics.curve import curve_stats
from vela.metrics.trades import TradeStats, trade_stats
from vela.run import studies
from vela.run.artifacts import runs_root, write_run
from vela.run.combo import run_combo
from vela.run.config import DEFAULTS as D
from vela.run.config import RunConfig
from vela.run.spec import RunSpec, SpecError, axes, parse_combo, read
from vela.run.spec import parse as parse_spec
from vela.strategy.gate import AlwaysOpen

#: Haircuts probed by `--breakeven`, in half-spreads.

EXIT_OK = 0
EXIT_MISSING = 3
EXIT_REFUSED = 4
EXIT_DENIED = 5
EXIT_FETCH_FAILED = 6
_EXIT_FOR = {"missing": EXIT_MISSING, "denied": EXIT_DENIED, "fetch": EXIT_FETCH_FAILED}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vela",
        description="Backtest a vertical spread on one symbol, from cached antlia data.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("symbol", help="underlying root, e.g. the ticker")
    parser.add_argument("--start", required=True, metavar="YYYY-MM-DD")
    parser.add_argument("--end", required=True, metavar="YYYY-MM-DD")
    parser.add_argument(
        "--as-of",
        default=None,
        metavar="TIMESTAMP",
        help="read the store as it stood at this moment (ISO 8601), so a "
        "result survives a vendor restatement; default is the newest data",
    )
    parser.add_argument(
        "--max-dte",
        type=int,
        default=D["max_dte"],
        help="must match the --max-dte the cache was filled with, or antlia "
        "reports the whole window uncovered",
    )

    shape = parser.add_argument_group("structure")
    shape.add_argument(
        "--right", choices=["P", "C"], default=D["right"], help="P: credit, C: debit"
    )
    shape.add_argument(
        "--moneyness", type=float, default=D["moneyness"], help="short strike / spot"
    )
    shape.add_argument("--width", type=float, default=D["width"], help="dollars between strikes")
    shape.add_argument(
        "--entry-dte", type=int, nargs=2, default=list(D["entry_dte"]), metavar=("LO", "HI")
    )

    exits = parser.add_argument_group("exits")
    exits.add_argument(
        "--take-profit", type=float, default=D["take_profit"], help="fraction of max profit"
    )
    exits.add_argument(
        "--stop-loss", type=float, default=D["stop_loss"], help="fraction of max loss"
    )
    exits.add_argument(
        "--exit-dte",
        type=int,
        default=-1 if D["exit_dte"] is None else D["exit_dte"],
        help="close at this DTE; -1 to disable",
    )

    book = parser.add_argument_group("book")
    book.add_argument("--max-concurrent", type=int, default=D["max_concurrent"])
    book.add_argument("--spacing", type=int, default=D["spacing"], help="min days between entries")
    book.add_argument("--cash", type=float, default=D["cash"])
    book.add_argument("--risk", type=float, default=D["risk"], help="capital at risk per entry")
    book.add_argument(
        "--cash-rate",
        type=float,
        default=D["cash_rate"],
        help="annual rate cash earns (ACT/365), and the benchmark excess return "
        "and Sharpe are measured against; default: --rate",
    )

    signal = parser.add_argument_group("signal")
    signal.add_argument(
        "--iv-rank",
        type=float,
        default=D["iv_rank"],
        metavar="MIN",
        help="gate entries on ATM IV rank; omit for the no-signal null",
    )
    signal.add_argument("--iv-lookback", type=int, default=D["iv_lookback"])
    signal.add_argument("--iv-warmup", type=int, default=D["iv_warmup"])

    costs = parser.add_argument_group("execution")
    costs.add_argument(
        "--haircut", type=float, default=D["haircut"], help="half-spreads crossed per leg"
    )
    costs.add_argument(
        "--commission", type=float, default=D["commission"], help="dollars per contract"
    )
    costs.add_argument(
        "--blackout",
        type=float,
        default=D["blackout"],
        metavar="FRAC",
        help="do not trade on sessions whose 17:15 mid is further than this "
        "from the 16:00 close (earnings dates); omit to trade through them",
    )
    costs.add_argument("--rate", type=float, default=D["rate"])
    costs.add_argument("--dividend-yield", type=float, default=D["dividend_yield"])

    out = parser.add_argument_group("output")
    out.add_argument(
        "--out",
        default=None,
        help="artifact root; '-' writes nothing (default: $VELA_RUNS, else ~/.vela/runs)",
    )
    out.add_argument("--label", default=None)
    out.add_argument(
        "--envelope",
        action="store_true",
        help="also run the pessimistic bound: re-ask at each session's low and "
        "act on a stop. The width of the band is the finding",
    )
    out.add_argument(
        "--breakeven",
        action="store_true",
        help="also report the haircut at which this configuration breaks even",
    )
    out.add_argument(
        "--fetch",
        action="store_true",
        help="allow antlia to fetch missing data (metered, slow); off by default",
    )
    return parser


def parse(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse, then resolve the defaults that depend on other flags or the
    environment -- here, so that `invocation` records what actually ran (the
    rate, the directory), not None."""
    args = build_parser().parse_args(argv)
    if args.cash_rate is None:
        args.cash_rate = args.rate
    if args.out is None:
        args.out = str(runs_root())
    return args


def config_from(args: argparse.Namespace) -> RunConfig:
    return RunConfig(
        symbol=args.symbol,
        start=args.start,
        end=args.end,
        as_of=_as_of(args.as_of),
        max_dte=args.max_dte,
        right=args.right,
        moneyness=args.moneyness,
        width=args.width,
        entry_dte=(args.entry_dte[0], args.entry_dte[1]),
        take_profit=args.take_profit,
        stop_loss=args.stop_loss,
        exit_dte=None if args.exit_dte < 0 else args.exit_dte,
        max_concurrent=args.max_concurrent,
        spacing=args.spacing,
        cash=args.cash,
        risk=args.risk,
        iv_rank=args.iv_rank,
        iv_lookback=args.iv_lookback,
        iv_warmup=args.iv_warmup,
        haircut=args.haircut,
        commission=args.commission,
        blackout=args.blackout,
        rate=args.rate,
        dividend_yield=args.dividend_yield,
        cash_rate=args.cash_rate,
    )


def build_file_parser() -> argparse.ArgumentParser:
    """The flags a strategy file still takes: they are about this invocation,
    not the strategy."""
    parser = argparse.ArgumentParser(
        prog="vela", description="Backtest the strategy a TOML file describes, from cached data."
    )
    parser.add_argument("file", help="a strategy file (config/*.toml)")
    parser.add_argument(
        "--as-of",
        default=None,
        metavar="TIMESTAMP",
        help="read the store as it stood then; overrides the file's data.as_of",
    )
    parser.add_argument(
        "--out", default=None, help=f"runs root (default: {runs_root()}); - writes nothing"
    )
    parser.add_argument("--label", default=None, help="overrides the file's label")
    parser.add_argument("--envelope", action="store_true", help="add the intraday-stop bound")
    parser.add_argument(
        "--breakeven", action="store_true", help="probe the haircut where P&L crosses zero"
    )
    parser.add_argument("--fetch", action="store_true", help="fill gaps from the vendor (metered)")
    return parser


@eventlog.command("vela")
def main(argv: Sequence[str] | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    if given and given[0].endswith(".toml"):
        return _main_file(given)

    args = parse(argv)
    config = config_from(args)
    gated = f"IVRank(>={args.iv_rank:g})" if args.iv_rank is not None else None
    return _execute(
        config,
        config,
        gated=gated,
        header=lambda market: _header(args, market),
        args=args,
        invocation={"argv": given, "args": vars(args)},
    )


def _main_file(given: list[str]) -> int:
    args = build_file_parser().parse_args(given)
    if args.out is None:
        args.out = str(runs_root())
    try:
        raw = read(args.file)
        if axes(raw):
            return _main_combo(raw, args, given)
        spec = parse_spec(raw, path=str(Path(args.file).expanduser()))
        if args.as_of is not None:
            spec = spec.with_data(as_of=_as_of(args.as_of))
    except SpecError as exc:
        print(f"vela: {exc}", file=sys.stderr)
        return 2
    args.label = args.label or spec.label
    args.cash_rate = spec.config.carry
    gated = spec.strategy().gate.name if spec.gated else None
    return _execute(
        spec,
        spec.config,
        gated=gated,
        header=lambda market: _spec_header(spec, market),
        args=args,
        invocation={"argv": given, "args": vars(args)},
        config={"path": spec.path, "file": spec.raw},
        split_at=spec.split_at,
    )


def _main_combo(raw: dict[str, Any], args: argparse.Namespace, given: list[str]) -> int:
    """A file with lists in it: every cell, one load of the data (Decision 32)."""
    combo = parse_combo(raw, path=str(Path(args.file).expanduser()))
    if args.as_of is not None:
        pinned = _as_of(args.as_of)
        combo = dataclasses.replace(
            combo,
            cells=tuple(
                dataclasses.replace(c, spec=c.spec.with_data(as_of=pinned)) for c in combo.cells
            ),
        )
    if args.label:
        combo = dataclasses.replace(combo, label=args.label)
    market = _load(combo.cells[0].spec.config, fetch=args.fetch)
    if isinstance(market, int):
        return market
    run_combo(
        combo,
        market,
        out=None if args.out == "-" else Path(args.out).expanduser(),
        envelope=args.envelope,
        breakeven=args.breakeven,
        invocation={"argv": given, "args": vars(args)},
    )
    return EXIT_OK


def _load(data: RunConfig, *, fetch: bool) -> MarketView | int:
    """The window, or the exit code that says why not."""
    if not fetch:
        # Provably offline: a covered read costs no vendor requests and never
        # authenticates. Set before antlia is touched.
        os.environ["ANTLIA_HISTORY_FETCH"] = "0"
    try:
        return data.load()
    except CorporateActionSuspected as exc:
        print(f"refusing to run:\n{exc}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as exc:
        kind = data_failure(exc)
        if kind is None:
            raise  # a bug, not a data problem: exit 1 with its traceback
        if kind == "missing":
            _explain_missing_data(data, exc)
        else:
            print(f"cannot run: {exc}", file=sys.stderr)
        return _EXIT_FOR[kind]


def _execute(
    recipe: studies.Recipe,
    data: RunConfig,
    *,
    gated: str | None,
    header: Callable[[MarketView], str],
    args: argparse.Namespace,
    invocation: dict[str, Any],
    config: dict[str, Any] | None = None,
    split_at: dt.date | None = None,
) -> int:
    """Load, run, run the null and the studies asked for, print, write.

    One path for flags and for files, so a strategy file and the flags it
    could equally be written as produce the same artifacts."""
    market = _load(data, fetch=args.fetch)
    if isinstance(market, int):
        return market

    engine = recipe.engine()

    result = studies.run(market, engine, recipe)
    # An ungated run is its own null; a gated one is read against one.
    null = None if gated is None else studies.run(market, engine, recipe, AlwaysOpen())
    print(header(market))
    if gated is None or null is None:
        _report("no gate (null)", result, data.carry)
    else:
        _report(gated, result, data.carry)
        _report("no gate (null)", null, data.carry)
        print("\n  A gated result that does not beat its own null has shown nothing.")

    _report_quality(result)

    envelope = studies.envelope(market, engine, recipe) if args.envelope else None
    if envelope is not None:
        _report_envelope(envelope)

    breakeven = studies.breakeven(market, recipe) if args.breakeven else None
    if breakeven is not None:
        _report_breakeven(breakeven)

    if split_at is not None:
        cut = studies.split(result, split_at, data.carry)
        print(f"\n  split at {split_at}:")
        for name, half in (("in-sample", cut.in_sample), ("out-of-sample", cut.out_of_sample)):
            t = half.trades
            print(f"    {name:<14} n={t.n:<3} net ${t.total_pnl:>9,.0f}  t={t.t_stat:>6.2f}")

    if args.out != "-":
        path = write_run(
            result,
            Path(args.out).expanduser() / data.symbol.lower(),
            market=market,
            engine=engine,
            strategy=recipe.strategy(),
            label=args.label,
            null=null,
            envelope=envelope,
            breakeven=breakeven,
            invocation=invocation,
            config=config,
            split_at=split_at,
        )
        print(f"\nartifacts: {path}")
    return EXIT_OK


# -- assembly -----------------------------------------------------------------


def _as_of(raw: str | None) -> dt.datetime | None:
    """An aware timestamp from the flag. Naive input is read as UTC.

    antlia stamps every append in UTC, so a naive timestamp compared against
    them would silently be off by the local offset -- and a provenance pin
    that is quietly wrong is worse than none.
    """
    if raw is None:
        return None
    parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


# -- reporting ----------------------------------------------------------------


def _header(args: argparse.Namespace, market: MarketView) -> str:
    first, last = market.sessions[0], market.sessions[-1]
    move = market.bar(last).close / market.bar(first).close - 1
    return (
        f"\n{args.symbol}  {first} .. {last}  ({len(market.sessions)} sessions, "
        f"underlying {move:+.1%})\n"
        f"  data {market.version}\n"
        f"  corporate actions: {market.corporate_actions}\n"
        f"  {args.right} vertical, short at {args.moneyness:g}x spot, ${args.width:g} wide, "
        f"{args.entry_dte[0]}-{args.entry_dte[1]} DTE\n"
        f"  fills cross {args.haircut:g} half-spreads at ${args.commission:g}/contract; "
        f"cash earns {args.cash_rate:.2%}\n"
    )


def _spec_header(spec: RunSpec, market: MarketView) -> str:
    first, last = market.sessions[0], market.sessions[-1]
    move = market.bar(last).close / market.bar(first).close - 1
    c = spec.config
    exits = ", ".join(_describe_exit(rule) for rule in spec.exits) or "held to expiry"
    return (
        f"\n{c.symbol}  {first} .. {last}  ({len(market.sessions)} sessions, "
        f"underlying {move:+.1%})\n"
        f"  data {market.version}\n"
        f"  corporate actions: {market.corporate_actions}\n"
        f"  {spec.strategy().name}, {spec.expiry.dte[0]}-{spec.expiry.dte[1]} DTE; exits: {exits}\n"
        f"  fills cross {c.haircut:g} half-spreads at ${c.commission:g}/contract; "
        f"cash earns {c.carry:.2%}\n"
        f"  from {spec.path}\n"
    )


def _describe_exit(rule: object) -> str:
    at, of, dte = (getattr(rule, k, None) for k in ("at", "of", "dte"))
    if dte is not None:
        return f"time {dte}d"
    return f"{type(rule).__name__} {at:g} of {of}"


def _report(label: str, result: Result, cash_rate: float) -> None:
    stats = trade_stats(result.trades)
    if stats.n == 0:
        print(f"  {label:<20} no trades")
        return
    curve = curve_stats(result.equity, initial=result.initial_cash, risk_free=cash_rate)
    lo, hi = stats.win_rate_ci
    print(
        f"  {label:<20} n={stats.n:<3} win {stats.win_rate:>5.1%} [{lo:.2f},{hi:.2f}]  "
        f"expect ${stats.expectancy:>8,.2f}  t={stats.t_stat:>6.2f}  "
        f"net ${stats.total_pnl:>9,.0f}  maxDD {curve.max_drawdown:>6.1%}"
    )
    print(
        f"  {'':<20} gross ${stats.gross_pnl:>9,.0f}  spread ${-stats.costs.spread:>9,.0f}  "
        f"commission ${-stats.costs.commission:>7,.0f}   {_verdict(stats)}"
    )
    sharpe = "n/a" if math.isnan(curve.sharpe) else f"{curve.sharpe:.2f}"
    print(
        f"  {'':<20} account {curve.total_return:>+6.2%}  cash alone "
        f"{curve.risk_free_return:>+6.2%}  excess {curve.excess_return:>+6.2%}  "
        f"interest ${result.interest:>7,.0f}  sharpe {sharpe}"
    )


def _verdict(stats: TradeStats) -> str:
    if stats.n < 30:
        return f"n={stats.n} is too small to conclude anything"
    return "significant" if stats.significant else "indistinguishable from zero"


def _report_envelope(envelope: studies.Envelope) -> None:
    print("\n  envelope (a bound each, never a ranking):")
    for label, bound in (
        ("close-only, optimistic", envelope.optimistic),
        ("intraday,   pessimistic", envelope.pessimistic),
    ):
        print(f"    {label:<26} n={bound.n:<3} ${bound.total_pnl:>10,.0f}")
    tail = " (inverted: stopping earlier helped)" if envelope.band > 0 else ""
    print(
        f"    -> band ${abs(envelope.band):,.0f}, {envelope.width:.0%} of the close-only "
        f"result{tail}"
    )


def _report_quality(result: Result) -> None:
    """Print what the run noticed about its own data.

    Always, including when every number is zero. "Checked, and clean" and
    "never checked" are different claims and should not print the same.
    """
    quality = result.quality
    if quality is None:
        return
    print(
        f"\n  data: {quality.sessions} sessions, "
        f"{quality.sessions_without_chain} without a chain; "
        f"{quality.unquoted_leg_days} of {quality.marked_leg_days} leg-days marked at "
        f"intrinsic ({quality.unquoted_rate:.1%})"
    )
    if quality.divergent_sessions:
        blocked = sum(1 for d in result.declined if d.reason.startswith("blackout"))
        note = f", {blocked} orders blacked out" if blocked else ""
        print(
            f"        {quality.divergent_sessions} sessions where the 17:15 quote "
            f"disagrees with the close (earnings); "
            f"{quality.decisions_on_divergent_sessions} trade decisions landed on "
            f"one{note}"
        )


def _report_breakeven(breakeven: studies.Breakeven) -> None:
    print("\n  break-even haircut (half-spreads crossed per leg):")
    for haircut, pnl in breakeven.points:
        print(f"    {haircut:>5.2f}   ${pnl:>10,.0f}")
    if breakeven.crossing is None:
        verdict = (
            "never positive -- the edge does not survive any crossing cost"
            if breakeven.points[0][1] <= 0
            else "positive at every haircut probed"
        )
        print(f"    -> {verdict}")
    else:
        print(
            f"    -> breaks even at {breakeven.crossing:.2f} half-spreads, i.e. fills within "
            f"{breakeven.crossing / 2:.0%} of the full spread from the mid"
        )


def _explain_missing_data(args: RunConfig | argparse.Namespace, exc: Exception) -> None:
    """Say exactly what to run. Never fetch an hour of data from inside a run."""
    print(f"cannot run: {exc}\n", file=sys.stderr)
    print("Warm the cache first. `plan` costs no vendor requests -- run it:", file=sys.stderr)
    print(
        f"\n  uv run antlia history plan option_eod {args.symbol} "
        f"--start {args.start} --end {args.end} --max-dte {args.max_dte}\n"
        f"  uv run antlia history fill equity_eod {args.symbol} "
        f"--start {args.start} --end {args.end}\n"
        f"  uv run antlia history fill option_eod {args.symbol} "
        f"--start {args.start} --end {args.end} --max-dte {args.max_dte} --workers 2\n",
        file=sys.stderr,
    )
    print(
        "Budget roughly 75 seconds per request -- a year of one symbol's chain is\n"
        "about an hour. Run ONE antlia history command at a time: a second one\n"
        "invalidates the first's ThetaData session and kills it.\n"
        "\n"
        "If the fill stalls at the same request count twice, a scope is permanently\n"
        "broken (ThetaData returns malformed rows for not-yet-expired contracts).\n"
        "End the window 45 days before the earliest unfilled expiration.",
        file=sys.stderr,
    )


if __name__ == "__main__":
    raise SystemExit(main())

"""`antlia history` -- the doctor, the planner, and the ingest command.

    antlia history                             # what is registered, what is held
    antlia history verify                      # one live round-trip per source
    antlia history check [--repair]            # is the store telling the truth?
    antlia history check --epoch               # once, writers stopped: committed reads only
    antlia history plan option_eod AAPL --start 2026-06-01 --end 2026-08-28
    antlia history fill option_eod AAPL --start 2026-06-01 --end 2026-08-28 --workers 2
    antlia history coverage option_eod AAPL --start 2026-06-01 --end 2026-08-28
    antlia history read equity_eod AAPL --start 2026-08-17 --end 2026-08-28
    antlia history ingests option_eod AAPL     # what --as-of accepts
    antlia history record SPY --max-dte 7 --strikes 745,775 --every 15m
    antlia history record SPY --max-dte 7 --strikes 745,775 --once
    antlia history recordings SPY              # every attempt, holes included

`plan` is the one to run first on a metered key: it prints how many vendor
requests a `fill` would make, and costs none of them. Against a source that
bills per request it also prints the estimate, and `fill` then needs that
estimate back, to the cent, and a budget that covers it:

    antlia history --source databento plan option_trade_quote SYMBOL --start ... --end ...
    antlia history --source databento fill option_trade_quote SYMBOL --start ... --end ... \
        --confirm-cost 3.17

**There is no `__main__.py`.** This is one subcommand of the `antlia` console
script (`antlia/cli.py`), so the command lives in one place instead of being
split between a module that holds it and a shim that exists only to satisfy
`python -m`. Where the entry point is not on PATH -- a source checkout with no
install -- `python -m antlia.cli history` runs the same thing.

The commands are a table, and their flags are reusable groups, because the
alternative -- a handler plus its own block of `add_argument` calls per command
-- is where a CLI quietly grows nine slightly different spellings of
`--max-dte`.
"""

from __future__ import annotations

import argparse
import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from antlia import auth, history
from antlia.auth.errors import AuthError
from antlia.history import attempts, ingest, integrity, ledger, recorder, store, types
from antlia.history.errors import HistoryError

Group = Callable[[argparse.ArgumentParser], None]


# -- reusable flag groups --------------------------------------------------


def target(parser: argparse.ArgumentParser) -> None:
    """Which table, and which symbols. `read` takes a universe in one frame."""
    parser.add_argument("table", choices=sorted(types.TABLES))
    parser.add_argument("symbol", nargs="+")


def dates(required: bool) -> Group:
    def add(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--start", required=required)
        parser.add_argument("--end", required=required)

    return add


def shape(parser: argparse.ArgumentParser) -> None:
    """Flags that change what gets *fetched*, not what is returned."""
    parser.add_argument("--expiration", action="append", help="repeatable; limits the plan")
    parser.add_argument("--max-dte", type=int, default=None)
    parser.add_argument("--min-dte", type=int, default=None)
    parser.add_argument(
        "--band",
        type=float,
        default=None,
        metavar="FRACTION",
        help="tick tables: strikes within this fraction of the previous close (0.15)",
    )


def refresh(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="re-fetch even where the ledger already covers it, appending a new version",
    )


def spend(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=int, default=None, help="cap the vendor requests")
    parser.add_argument(
        "--confirm-cost",
        type=float,
        default=None,
        metavar="DOLLARS",
        help="a priced source's estimate from `plan`, to the cent; required to spend",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="requests in flight at once; clamped to the vendor's ceiling, "
        "and to 1 for a single-threaded SDK",
    )


def rows(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--rows", type=int, default=20)
    parser.add_argument("--every", action="store_true", help="every append, not the newest per key")
    parser.add_argument("--as-of", default=None, metavar="TIMESTAMP", help="hide later appends")


def repairable(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repair",
        action="store_true",
        help="quarantine bad files, clear leaked staging, delete uncommitted writes",
    )
    parser.add_argument(
        "--epoch",
        action="store_true",
        help="from now on read only committed writes (once; every writer stopped first)",
    )


def recording(parser: argparse.ArgumentParser) -> None:
    """What to record and how often. The slice is `live.option_chain()`'s."""
    parser.add_argument("symbol")
    parser.add_argument("--every", default="15m", help="grid step, 09:30-16:00 New York (15m)")
    parser.add_argument("--once", action="store_true", help="record one snapshot now, any hour")
    parser.add_argument("--min-dte", type=int, default=None)
    parser.add_argument("--max-dte", type=int, default=None)
    parser.add_argument("--strikes", default=None, metavar="LO,HI", help="default: +/-15%%")
    parser.add_argument("--rights", default="CP", help="C, P or CP")
    parser.add_argument("--profile", default=None, help="ibkr profile (default: paper)")
    parser.add_argument(
        "--client-id",
        type=int,
        default=recorder.CLIENT_ID,
        help=f"gateway client id ({recorder.CLIENT_ID}; 900+ is antlia's automatic range)",
    )


def maybe_symbol(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("symbol", nargs="?", default=None)


def one_symbol(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("symbol", nargs="?", default="AAPL")


# -- what each command does ------------------------------------------------


def _human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.0f}B"


def _plan_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """The plan-shaping options, for the commands that take `shape`."""
    out: dict[str, Any] = {"source": args.source, "store": args.store}
    for flag in ("max_dte", "min_dte", "band"):
        if getattr(args, flag, None) is not None:
            out[flag] = getattr(args, flag)
    if getattr(args, "expiration", None):
        out["expirations"] = args.expiration
    return out


def doctor(args: argparse.Namespace) -> int:
    base = history.path(args.store)
    print(f"store    {base}")
    print(f"chain    {', '.join(history.chain())}")
    listed = store.sources(base)
    for name in listed:
        known = history.source(name).tables if name in history.chain() else ()
        for table in sorted(known):
            files, size = store.size(base, name, table)
            found = ledger.symbols(base, name, table)
            if not files and not found:
                continue
            shown = ", ".join(found[:8]) + (" ..." if len(found) > 8 else "")
            print(f"  {name}:{table:<12} {files:>4} files  {_human(size):>8}  {shown}")
    if not listed:
        print("         (empty -- nothing has been ingested yet)")
    return 0


def verify(args: argparse.Namespace) -> int:
    # `--source` narrows it, which is what you want on a machine with a key for
    # one vendor and not the others: a doctor that always shows a red line for
    # a source you never configured stops being read.
    failed = 0
    for name in [args.source] if args.source else history.chain():
        try:
            print(f"ok {name}: {history.source(name).verify()}")
        except (AuthError, HistoryError) as exc:
            failed += 1
            print(f"FAILED {name}: {exc}")
    return 1 if failed else 0


def check(args: argparse.Namespace) -> int:
    if args.epoch:
        try:
            at = integrity.begin_epoch(store.root(args.store))
        except integrity.Busy as exc:
            print(f"refused  {exc}")
            return 2
        print(f"epoch    {at.isoformat()}: writes from now on are read once committed")
    problems = history.check(source=args.source, store=args.store, repair=args.repair)
    if not problems:
        print("ok       nothing wrong with the store")
        return 0
    for problem in problems:
        print(problem)
    if args.repair:
        left = [p for p in problems if not p.repairable]
        print(f"\nrepaired {len(problems) - len(left)}; {len(left)} need a re-fetch")
    else:
        print(f"\n{len(problems)} problems. Re-run with --repair to quarantine and clean up.")
    return 1


def horizon(args: argparse.Namespace) -> int:
    src: Any = history.source(args.source)
    measure = getattr(src, "measure_earliest", None)
    declared = src.earliest("equity_eod")
    if measure is None:
        print(f"{src.name} does not measure a horizon; it declares {declared}")
        return 0
    print(f"declared  {declared}")
    found = measure(args.symbol)
    print(f"measured  {found}   ({args.symbol})")
    if found != declared:
        print(f"\nThe window has moved. Set ANTLIA_THETADATA_EARLIEST={found}, or update")
        print("MEASURED_EARLIEST in antlia/history/thetadata.py.")
    return 0


def plan(args: argparse.Namespace) -> int:
    for symbol in args.symbol:
        intent = history.plan(
            args.table, symbol, args.start, args.end, refresh=args.refresh, **_plan_kwargs(args)
        )
        print(intent)
        if args.verbose:
            for request in intent.requests:
                print(f"  {request}")
        if intent.cost is not None:
            budget, billed = history.spending(intent.source, store=args.store)
            cap = "none set: nothing may be spent" if budget is None else f"${budget:,.2f}"
            print(f"  budget {cap}; already billed ${billed:,.2f}")
            if intent.requests:
                print(f"  to run it: fill ... --confirm-cost {intent.cost:.2f}")
    return 0


def fill(args: argparse.Namespace) -> int:
    def progress(request: ingest.Request, entry: ledger.Entry) -> None:
        if args.verbose or entry.status == ledger.DENIED:
            print(f"  {entry}")

    # One symbol at a time, because a Report is about one symbol. The
    # parallelism that matters is inside a symbol's own request list.
    for symbol in args.symbol:
        print(
            history.fill(
                args.table,
                symbol,
                args.start,
                args.end,
                limit=args.limit,
                workers=args.workers,
                refresh=args.refresh,
                progress=progress,
                confirm_cost=args.confirm_cost,
                **_plan_kwargs(args),
            )
        )
    return 0


def coverage(args: argparse.Namespace) -> int:
    for symbol in args.symbol:
        print(history.coverage(args.table, symbol, args.start, args.end, **_plan_kwargs(args)))
    return 0


def read(args: argparse.Namespace) -> int:
    reader = history.option_eod if args.table == "option_eod" else history.equity_eod
    # The shape flags are passed through, and for options they matter: this
    # never fetches, so a window filled at `--max-dte 20` reads back only when
    # asked the same way. Without them the plan considers every expiration and
    # reports the window uncovered while the rows you want are sitting there.
    data = reader(
        args.symbol,
        args.start,
        args.end,
        fetch=False,
        latest=not args.every,
        as_of=dt.datetime.fromisoformat(args.as_of) if args.as_of else None,
        **_plan_kwargs(args),
    )
    print(data.slice(0, args.rows))
    print(f"{data.num_rows} rows")
    return 0


def ingests(args: argparse.Namespace) -> int:
    for symbol in args.symbol:
        stamps = history.ingests(args.table, symbol, source=args.source, store=args.store)
        print(f"{symbol} {args.table}: {len(stamps)} writes")
        shown = stamps if (args.verbose or len(stamps) <= 6) else [*stamps[:3], None, *stamps[-3:]]
        for stamp in shown:
            print(f"  {stamp.isoformat()}" if stamp else f"  ... {len(stamps) - 6} more (-v)")
    return 0


def record(args: argparse.Namespace) -> int:
    options: dict[str, Any] = {"rights": args.rights}
    for flag in ("min_dte", "max_dte", "profile"):
        if getattr(args, flag) is not None:
            options[flag] = getattr(args, flag)
    if args.strikes:
        lo, hi = (float(x) for x in args.strikes.split(","))
        options["strikes"] = (lo, hi)
    base = history.path(args.store)
    if args.once:
        attempt = recorder.record_once(
            args.symbol, options, recorder.now(), base, client_id=args.client_id
        )
        attempts.write(base, [attempt])
        print(attempt)
        return 0 if attempt.status != attempts.FAILED else 1
    every = recorder.parse_every(args.every)
    first = recorder.next_tick(recorder.now(), every)
    print(f"recording {args.symbol} every {args.every}, 09:30-16:00 New York, weekdays")
    print(f"next      {first.astimezone(recorder.NY):%a %Y-%m-%d %H:%M %Z}   (Ctrl+C stops)")
    try:
        recorder.run(args.symbol, options, every, base, client_id=args.client_id)
    except KeyboardInterrupt:
        print("stopped")
    return 0


def recordings(args: argparse.Namespace) -> int:
    log = history.recordings(args.symbol, store=args.store)
    if not log.num_rows:
        print("no recording attempts yet")
        return 0
    shown = log.to_pylist()
    if not args.verbose and len(shown) > 30:
        print(f"... {len(shown) - 30} earlier (-v for all)")
        shown = shown[-30:]
    for row in shown:
        took = ""
        if row["started_at"] and row["finished_at"]:
            took = f"{(row['finished_at'] - row['started_at']).total_seconds():6.1f}s"
        print(
            f"{row['scheduled_at']:%Y-%m-%d %H:%M}Z {row['symbol']:<6} {row['status']:<7} "
            f"{row['rows']:>6} rows {took:>7}  {row['detail']}"
        )
    counts: dict[str, int] = {}
    for row in log.to_pylist():
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    print("total    " + ", ".join(f"{n} {status}" for status, n in sorted(counts.items())))
    return 0


# -- the table -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    help: str
    run: Callable[[argparse.Namespace], int]
    groups: tuple[Group, ...] = field(default_factory=tuple)


COMMANDS: tuple[Command, ...] = (
    Command("doctor", "what is registered and what is held", doctor),
    Command("verify", "one live round-trip per source", verify),
    Command("check", "unreadable, leaked or uncommitted writes, mismatches", check, (repairable,)),
    Command("horizon", "measure how far back this plan may read", horizon, (one_symbol,)),
    Command(
        "plan",
        "what a fill would ask for, without asking",
        plan,
        (target, dates(True), shape, refresh),
    ),
    Command(
        "fill",
        "fetch and store what is missing",
        fill,
        (target, dates(True), shape, refresh, spend),
    ),
    Command(
        "coverage", "what is held, missing and denied", coverage, (target, dates(False), shape)
    ),
    Command("read", "print stored rows (never fetches)", read, (target, dates(True), shape, rows)),
    Command("ingests", "the moments --as-of can be given", ingests, (target, dates(False))),
    Command("record", "keep live option chains on a schedule", record, (recording,)),
    Command("recordings", "every recording attempt, holes included", recordings, (maybe_symbol,)),
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="antlia history", description=__doc__)
    parser.add_argument("--store", default=None, help="store root; default $ANTLIA_STORE")
    parser.add_argument("--source", default=None, help="which adapter; default the chain's first")
    parser.add_argument("-v", "--verbose", action="store_true")
    subs = parser.add_subparsers(dest="command")
    for command in COMMANDS:
        sub = subs.add_parser(command.name, help=command.help)
        for group in command.groups:
            group(sub)

    args = parser.parse_args(argv)
    chosen = {c.name: c.run for c in COMMANDS}
    run = chosen.get(args.command, doctor)
    try:
        return run(args)
    except (AuthError, HistoryError) as exc:
        print(f"FAILED   {exc}")
        return 1
    finally:
        auth.close_all()

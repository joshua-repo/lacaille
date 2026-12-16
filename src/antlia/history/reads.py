"""The read surfaces: canonical rows out of the store, in one shape.

Every function here is a *read*. Nothing in this file writes to `raw/` -- that
is `history.writes`, and keeping the two apart in the layout is what makes the
layer's central rule visible: **several read surfaces, exactly one write path**.

`fetch=` is the one place a read may cause a write, and it does so by calling
the write path rather than by writing itself.
"""

from __future__ import annotations

import datetime as dt
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from antlia.history import ingest, ledger, listing, registry
from antlia.history import store as storage
from antlia.history.errors import NotCovered
from antlia.history.types import (
    DATED,
    LISTED,
    RECORDED,
    Coverage,
    Frame,
    Holding,
    Window,
    as_date,
    fetched,
    merge,
)
from antlia.history.types import table as spec_for
from antlia.history.types import window as window_for
from antlia.schema import CALL, PUT

#: Flips the `fetch=` default for the whole process. Set it to 0/false and a
#: read that is not covered raises instead of quietly spending requests.
ENV_FETCH = "ANTLIA_HISTORY_FETCH"


def default_fetch() -> bool:
    """Whether a read fills its own gaps when nothing says otherwise."""
    raw = os.environ.get(ENV_FETCH)
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off", ""}


def _priced_fix(src: Any, table: str, symbol: str, missing: list[Window]) -> str | None:
    """The hint for a priced source: plan it, then fill with the confirmed cost."""
    if not src.priced or not missing:
        return None
    span = f"--start {missing[0].start} --end {missing[-1].end}"
    return (
        f"antlia history --source {src.name} plan {table} {symbol} {span}, "
        f"then the same with fill and --confirm-cost <the plan's estimate>"
    )


def _match(symbol: str | Sequence[str], column: str = "symbol") -> tuple[str, list[str]]:
    """A `symbol` predicate for one name or several, and the names it binds.

    Reads take a universe because a pooled backtest wants one frame with a
    `symbol` column, not N frames it has to concatenate. The write path stays
    single-symbol: a `Report` is about one symbol, and a function whose return
    type changes with the shape of an argument is worse than a loop.
    """
    names = [symbol] if isinstance(symbol, str) else list(dict.fromkeys(symbol))
    if not names:
        raise ValueError("no symbol given")
    if len(names) == 1:
        return f'"{column}" = ?', names
    return f'"{column}" IN ({", ".join("?" for _ in names)})', names


#: The keys of the provenance every read result carries, as Arrow schema
#: metadata (bytes, like all Arrow metadata). One value per read, so not a
#: column: which table, which source answered, how it arrived, and the
#: `as_of` and `latest` it was read with.
PROVENANCE_KEYS = (
    "antlia.table",
    "antlia.source",
    "antlia.origin",
    "antlia.as_of",
    "antlia.latest",
)


def provenance(
    table: str, source: str, *, as_of: dt.datetime | None, latest: bool
) -> dict[str, str]:
    """What a read result says about itself. `origin` is `recorded` or `fetched`."""
    return {
        "antlia.table": table,
        "antlia.source": source,
        "antlia.origin": "recorded" if table in RECORDED else "fetched",
        "antlia.as_of": as_of.isoformat() if as_of is not None else "",
        "antlia.latest": "true" if latest else "false",
    }


def _stamped(data: Any, about: dict[str, str]) -> Any:
    """`data` with `about` merged into its schema metadata."""
    merged = {**(data.schema.metadata or {}), **{k.encode(): v.encode() for k, v in about.items()}}
    return data.replace_schema_metadata(merged)


def _as_frame(data: Any, frame: Frame, about: dict[str, str] | None = None) -> Any:
    """The result in the caller's dataframe library, carrying its provenance.

    Arrow keeps `about` in the schema metadata; pandas in `DataFrame.attrs`
    under `"antlia"`. polars has no slot for it, so a polars caller that
    needs to know the source asks for arrow.
    """
    if about is not None:
        data = _stamped(data, about)
    if frame == "arrow":
        return data
    if frame == "pandas":
        out = data.to_pandas()
        if about is not None:
            out.attrs["antlia"] = dict(about)
        return out
    if frame == "polars":
        import polars

        return polars.from_arrow(data)
    raise ValueError(f"unknown frame {frame!r}; use 'arrow', 'pandas' or 'polars'")


def _right(value: str) -> str:
    text = str(value).strip().upper()
    if text in {"C", "CALL"}:
        return CALL
    if text in {"P", "PUT"}:
        return PUT
    raise ValueError(f"unknown right {value!r}; use 'C'/'call' or 'P'/'put'")


def _read(
    table_name: str,
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    source: str | None,
    fetch: bool | None,
    frame: Frame,
    store: str | Path | None,
    latest: bool,
    as_of: dt.datetime | None,
    workers: int,
    where: list[str],
    params: list[Any],
    **options: Any,
) -> Any:
    base, src = registry.bind(source, store, table_name)
    spec = spec_for(table_name)
    span = window_for(start, end)
    predicate, names = _match(symbol, spec.subject)

    if fetch is None:
        fetch = default_fetch()
    if src.priced:
        # A read never spends money: a priced source is filled by an explicit,
        # confirmed `fill`, and a read of what it has not filled says so.
        fetch = False

    for name in names:
        # Per symbol, because the expiration listing is per symbol: planning a
        # universe against one member's chain would fetch the wrong contracts
        # for every other member of it.
        scoped = listing.planned(spec.name, name, options, source=source, store=store, fetch=fetch)
        scoped = scoped or {}
        if fetch:
            ingest.run(base, src, spec, name, span, workers=workers, **scoped)
            continue
        intent = ingest.plan(base, src, spec, name, span, price=False, **scoped)
        if intent.requests:
            # The first uncovered symbol names itself and the command that
            # fixes it. Naming all of them would produce a hint you cannot run.
            missing = merge(r.window for r in intent.requests)
            raise NotCovered(
                spec.name, name, missing, src.name, fix=_priced_fix(src, spec.name, name, missing)
            )

    data = _held(base, src, spec, span, predicate, names, where, params, latest, as_of)
    return _as_frame(data, frame, provenance(spec.name, src.name, as_of=as_of, latest=latest))


def _held(
    base: Path,
    src: Any,
    spec: Any,
    span: Window,
    predicate: str,
    names: list[str],
    where: list[str],
    params: list[Any],
    latest: bool,
    as_of: dt.datetime | None,
) -> Any:
    """The rows the store holds for the window, projected. No plan, no fetch."""
    if spec.name not in DATED and "date" in spec.names:
        # An undated table has no partition to prune by, so its window is an
        # ordinary predicate on the projected `date`.
        where = ['"date" BETWEEN ? AND ?', *where]
        params = [span.start, span.end, *params]

    return storage.read(
        base,
        src.name,
        spec,
        src.projection(spec.name),
        start=span.start,
        end=span.end,
        where=[predicate, *where],
        params=[*names, *params],
        latest=latest,
        as_of=as_of,
    )


def _contract_filters(
    expiration: str | dt.date | None,
    right: str | None,
    strikes: tuple[float, float] | None,
) -> tuple[list[str], list[Any]]:
    """Row filters on an option table's contract columns."""
    where: list[str] = []
    params: list[Any] = []
    if expiration is not None:
        where.append('"expiration" = ?')
        params.append(as_date(expiration))
    if right is not None:
        where.append('"right" = ?')
        params.append(_right(right))
    if strikes is not None:
        where.append('"strike" BETWEEN ? AND ?')
        params.extend([float(strikes[0]), float(strikes[1])])
    return where, params


def equity_eod(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    source: str | None = None,
    fetch: bool | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
    workers: int = 1,
) -> Any:
    """Daily bars: OHLCV plus the closing NBBO, one row per symbol per session.

    `symbol` may be a list, in which case one frame comes back and the `symbol`
    column tells the rows apart.

    `latest=False` returns every append rather than the newest per session, and
    `as_of` hides everything ingested after a moment -- together they are how
    you ask what a source said about a date *as of* a past ingest, which is the
    reason restatements resolve at read time and not at write.
    """
    return _read(
        "equity_eod",
        symbol,
        start,
        end,
        source=source,
        fetch=fetch,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
        workers=workers,
        where=[],
        params=[],
    )


def option_contract(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    expiration: str | dt.date | None = None,
    right: str | None = None,
    strikes: tuple[float, float] | None = None,
    source: str | None = None,
    fetch: bool | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """Every option contract listed on each session, as the source defined it.

    One row per contract per session per listing venue. `occ` is the contract's
    OCC symbol; `root` differs from `symbol` on an adjusted contract. This is
    the list a tick table's universe is chosen from.
    """
    where, params = _contract_filters(expiration, right, strikes)
    return _read(
        "option_contract",
        symbol,
        start,
        end,
        source=source,
        fetch=fetch,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
        workers=1,
        where=where,
        params=params,
    )


def _ticks(
    table_name: str,
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    max_dte: int,
    band: float,
    expiration: str | dt.date | None,
    right: str | None,
    strikes: tuple[float, float] | None,
    source: str | None,
    frame: Frame,
    store: str | Path | None,
    latest: bool,
    as_of: dt.datetime | None,
) -> Any:
    """A tick table, store only. `max_dte`/`band` name the universe it was filled with.

    The universe is part of what was fetched (the ledger scope), so a read has
    to name the same one to be told whether it is covered. The row filters
    (`expiration`, `right`, `strikes`) narrow what comes back and cost nothing.
    """
    where, params = _contract_filters(expiration, right, strikes)
    return _read(
        table_name,
        symbol,
        start,
        end,
        source=source,
        fetch=False,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
        workers=1,
        where=where,
        params=params,
        max_dte=max_dte,
        band=band,
    )


def option_trade_quote(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    max_dte: int = 60,
    band: float = 0.15,
    expiration: str | dt.date | None = None,
    right: str | None = None,
    strikes: tuple[float, float] | None = None,
    source: str | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """Every option trade with the NBBO at that moment. Never fetches: fill it first.

    There is no aggressor side (OPRA does not send one) and no canonical
    sale condition. `ts` is the event time; `ts_ns` is the same, exact.
    """
    return _ticks(
        "option_trade_quote",
        symbol,
        start,
        end,
        max_dte=max_dte,
        band=band,
        expiration=expiration,
        right=right,
        strikes=strikes,
        source=source,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
    )


def option_quote_tick(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    max_dte: int = 60,
    band: float = 0.15,
    expiration: str | dt.date | None = None,
    right: str | None = None,
    strikes: tuple[float, float] | None = None,
    source: str | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """Every change of an option's NBBO. Never fetches: fill it first."""
    return _ticks(
        "option_quote_tick",
        symbol,
        start,
        end,
        max_dte=max_dte,
        band=band,
        expiration=expiration,
        right=right,
        strikes=strikes,
        source=source,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
    )


def option_quote_1s(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    max_dte: int = 60,
    band: float = 0.15,
    expiration: str | dt.date | None = None,
    right: str | None = None,
    strikes: tuple[float, float] | None = None,
    source: str | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """An option's NBBO once a second, as the source samples it. Never fetches."""
    return _ticks(
        "option_quote_1s",
        symbol,
        start,
        end,
        max_dte=max_dte,
        band=band,
        expiration=expiration,
        right=right,
        strikes=strikes,
        source=source,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
    )


def rate_daily(
    series: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    source: str | None = None,
    fetch: bool | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """Daily interest rates, one row per series per observation date.

    `series` is antlia's name (`"UST_3M"`, `"SOFR"`, ...), never a vendor's.
    `rate` is annualised and a decimal -- 0.0422, not 4.22 -- on the series' own
    basis, and NULL where the source published no value for a date.

    The default source is the first in the chain that serves `rate_daily`, so
    naming none reaches FRED while `equity_eod` still reaches ThetaData.
    """
    return _read(
        "rate_daily",
        series,
        start,
        end,
        source=source,
        fetch=fetch,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
        workers=1,
        where=[],
        params=[],
    )


def _events(
    table_name: str,
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    **kw: Any,
) -> Any:
    return _read(table_name, symbol, start, end, workers=1, where=[], params=[], **kw)


def splits(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    source: str | None = None,
    fetch: bool | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """Splits with an ex-date in the window, one row each.

    `ratio` is new shares per old. From Yahoo it is a price adjustment factor,
    so a spin-off appears here too, as a non-integer ratio (GE 2023: 1.281).
    """
    return _events(
        "split",
        symbol,
        start,
        end,
        source=source,
        fetch=fetch,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
    )


def dividends(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    source: str | None = None,
    fetch: bool | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """Dividends with an ex-date in the window, in the listing's `currency`.

    Yahoo states every amount adjusted for the splits since, and re-adjusts
    after each new one; a refresh appends that, and `as_of` reads an earlier
    fetch's amounts.
    """
    return _events(
        "dividend",
        symbol,
        start,
        end,
        source=source,
        fetch=fetch,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
    )


def earnings(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    source: str | None = None,
    fetch: bool | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """Reported earnings announcements in the window: when, and the EPS surprise.

    Only announcements old enough to be fixed; an upcoming date moves, and is
    not here. An ETF has none, and reads as an empty frame.
    """
    return _events(
        "earnings",
        symbol,
        start,
        end,
        source=source,
        fetch=fetch,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
    )


def option_eod(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    expiration: str | dt.date | None = None,
    right: str | None = None,
    strikes: tuple[float, float] | None = None,
    dte: tuple[int, int] | None = None,
    max_dte: int | None = None,
    min_dte: int | None = None,
    source: str | None = None,
    fetch: bool | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
    workers: int = 1,
) -> Any:
    """Daily bars for a symbol's option chain: one row per contract per session.

    The filters split into two kinds, and the difference costs real money:

    - **`max_dte` / `min_dte` shape what gets fetched.** They drop whole
      expirations from the plan, so a warm-up asking for 45-day options does
      not pay for five-year LEAPs.
    - **`expiration`, `right`, `strikes`, `dte` shape what comes back.** They
      filter rows already in the store and cost nothing.

    `dte` is `(low, high)` inclusive, in calendar days from the session to the
    expiration -- date to date, so a contract expiring on the session itself is
    0, not -1.
    """
    where, params = _contract_filters(expiration, right, strikes)
    if dte is not None:
        where.append('date_diff(\'day\', "date", "expiration") BETWEEN ? AND ?')
        params.extend([int(dte[0]), int(dte[1])])

    shape: dict[str, Any] = {}
    if max_dte is not None:
        shape["max_dte"] = max_dte
    if min_dte is not None:
        shape["min_dte"] = min_dte
    if dte is not None:
        # A row filter implies the fetch plan: there is no point paying for
        # expirations whose every row this read would then discard.
        shape.setdefault("min_dte", dte[0])
        shape.setdefault("max_dte", dte[1])
    if expiration is not None:
        shape["expirations"] = [as_date(expiration)]

    return _read(
        "option_eod",
        symbol,
        start,
        end,
        source=source,
        fetch=fetch,
        frame=frame,
        store=store,
        latest=latest,
        as_of=as_of,
        workers=workers,
        where=where,
        params=params,
        **shape,
    )


def option_quotes(
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    source: str | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
    snapshot_at: dt.datetime | None = None,
) -> Any:
    """Recorded option snapshots, one row per contract per snapshot.

    Only what `history.record()` kept: nothing is fetched, ever, and a day
    with no recording is simply absent. Group by `snapshot_at` to take one
    snapshot at a time, or pass `snapshot_at=` (a live `Snapshot.snapshot_at`,
    or a value read back) to get exactly that one. The columns are
    `antlia.schema.OPTION_QUOTE`'s, the same as the live read that produced
    them.
    """
    base, src = registry.bind(source, store, "option_quote")
    spec = spec_for("option_quote")
    span = window_for(start, end)
    predicate, names = _match(symbol, spec.subject)
    where: list[str] = [predicate]
    params: list[object] = list(names)
    if snapshot_at is not None:
        where.append('"snapshot_at" = ?')
        params.append(snapshot_at)
    data = storage.read(
        base,
        src.name,
        spec,
        src.projection(spec.name),
        start=span.start,
        end=span.end,
        where=where,
        params=params,
        latest=latest,
        as_of=as_of,
    )
    return _as_frame(data, frame, provenance(spec.name, src.name, as_of=as_of, latest=latest))


def coverage(
    table_name: str,
    symbol: str,
    start: str | dt.date | None = None,
    end: str | dt.date | None = None,
    *,
    source: str | None = None,
    store: str | Path | None = None,
    **options: Any,
) -> Coverage:
    """What the store holds for a table and symbol, and what it does not.

    Answers **completeness, never quality**: whether every day in the window is
    accounted for, not whether the prices are any good. The second question is
    a judgement call and belongs to the consumer, or to a derived table that
    says in its name which rule it applied.

    `missing` was never fetched. `denied` the source refused and will refuse
    again. Keeping them apart is what stops a fetch loop retrying a permanent
    answer forever.

    For an option table the answer is only as good as the expiration listing it
    was computed from, so `Coverage.listed_at` carries when that was fetched
    and `complete` is False while it is too old to vouch for the window. A gap
    in an expiration the listing never knew about is not a gap this function
    could have found.
    """
    spec = fetched(table_name)
    base, src = registry.bind(source, store, table_name)

    held = ledger.windows(base, src.name, spec.name, symbol)
    refused = ledger.denied(base, src.name, spec.name, symbol)
    rows = ledger.rows_for(base, src.name, spec.name, symbol)
    listed = ledger.listed_at(base, src.name, symbol) if spec.name in LISTED else None

    def report(requested: Window | None, missing: list[Window], denied: list[Window]) -> Coverage:
        """The three fields that vary, over the six that do not."""
        return Coverage(
            table=spec.name,
            symbol=symbol,
            source=src.name,
            requested=requested,
            held=held,
            missing=missing,
            denied=denied,
            rows=rows,
            listed_at=listed,
        )

    if start is None or end is None:
        return report(None, [], refused)

    requested = window_for(start, end)
    # A question about the store is answered from the store: never a vendor
    # call, and "no listing" means the window is missing, not complete.
    scoped = listing.planned(
        spec.name, symbol, options, source=source, store=store, fetch=False, required=False
    )
    if scoped is None:
        return report(requested, [requested], refused)

    intent = ingest.plan(base, src, spec, symbol, requested, price=False, **scoped)
    if intent.beyond_horizon is not None:
        # Outside the plan's entitlement. It is not missing -- nothing will
        # ever fill it -- and reporting it as complete would let a backtest run
        # over a window a third of which the source cannot serve.
        refused = merge([*refused, intent.beyond_horizon])
    missing = [r.window for r in intent.requests]
    if intent.unpublished is not None:
        # Not requested yet because the source has not summarised it, but
        # still not held: before the close, a window ending today is missing
        # today, and calling it complete is the wrong answer the bound exists
        # to prevent.
        missing.append(intent.unpublished)
    return report(requested, merge(missing), refused)


def ingests(
    table_name: str,
    symbol: str | None = None,
    *,
    source: str | None = None,
    store: str | Path | None = None,
) -> list[dt.datetime]:
    """The moments `as_of` can be given, oldest first.

    Each is when one write landed -- one per vendor request, not one per fill,
    so a forty-expiration warm-up leaves forty. That is what makes `as_of` mean
    "what existed at this instant" rather than "what the run eventually
    produced". To reproduce a past study use the timestamp that study recorded;
    to reproduce the state before a restatement, the last one from before it.
    """
    base, src = registry.bind(source, store, table_name)
    return storage.ingests(base, src.name, spec_for(table_name), symbol)


def browse(
    table_name: str,
    symbol: str | Sequence[str],
    start: str | dt.date,
    end: str | dt.date,
    *,
    expiration: str | dt.date | None = None,
    right: str | None = None,
    strikes: tuple[float, float] | None = None,
    limit: int | None = None,
    source: str | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
    latest: bool = True,
    as_of: dt.datetime | None = None,
) -> Any:
    """The rows the store holds, newest first -- **for looking, never for a backtest.**

    Same projection, `latest` and `as_of` as every read, but **no plan and no
    fetch**, so there is no completeness promise: a window half held returns
    the half. It exists for a viewer, which cannot know the `max_dte` a fill
    used and would otherwise get `NotCovered` from `option_eod(fetch=False)`.
    A consumer that needs the window whole reads `equity_eod` / `option_eod`.

    `expiration`, `right` and `strikes` filter option tables. Rows come
    newest session first, then by the table's key; `limit` caps them.
    """
    spec = spec_for(table_name)
    base, src = registry.bind(source, store, table_name)
    predicate, names = _match(symbol, spec.subject)
    where: list[str] = []
    params: list[Any] = []
    if {"expiration", "strike", "right"} <= set(spec.names):
        where, params = _contract_filters(expiration, right, strikes)
    elif (expiration, right, strikes) != (None, None, None):
        raise ValueError(f"{spec.name} has no contract columns to filter on")
    data = _held(
        base, src, spec, window_for(start, end), predicate, names, where, params, latest, as_of
    )
    order = [("date", "descending")] + [(k, "ascending") for k in spec.key if k != "date"]
    data = data.sort_by(order)
    if limit is not None:
        data = data.slice(0, limit)
    return _as_frame(data, frame, provenance(spec.name, src.name, as_of=as_of, latest=latest))


def spending(source: str, *, store: str | Path | None = None) -> tuple[float | None, float]:
    """`(budget, billed)` in dollars at a priced source: the cap and what is spent.

    Metadata from the ledger and the source's own settings; reads no `raw/`
    file and opens no session. A free source answers `(None, 0.0)`.
    """
    base, src = registry.bind(source, store)
    if not src.priced:
        return (None, 0.0)
    return (src.budget(), ledger.spent(base, src.name))


def holdings(*, store: str | Path | None = None) -> list[Holding]:
    """What the store holds: one `Holding` per source, table and symbol.

    From the ledger alone, like `coverage()`: no `raw/` file is read and no
    session opened, so a dashboard may ask on every change. Recorded tables
    keep no ledger and do not appear; `recordings()` is theirs.
    """
    return ledger.holdings(storage.root(store))


def symbols(
    table_name: str, *, source: str | None = None, store: str | Path | None = None
) -> list[str]:
    """Every symbol the store has been asked about for this table."""
    base, src = registry.bind(source, store, table_name)
    return ledger.symbols(base, src.name, spec_for(table_name).name)


__all__ = [
    "ENV_FETCH",
    "browse",
    "coverage",
    "default_fetch",
    "dividends",
    "earnings",
    "equity_eod",
    "holdings",
    "ingests",
    "option_eod",
    "option_quotes",
    "rate_daily",
    "splits",
    "symbols",
]


def recordings(
    symbol: str | None = None,
    *,
    table: str | None = None,
    frame: Frame = "arrow",
    store: str | Path | None = None,
) -> Any:
    """Every attempt the recorder made, oldest first -- including the failures.

    One row per attempt: when it was scheduled, started and finished, the
    slice asked for, the rows kept, and `ok` / `empty` / `failed` /
    `skipped`. This is how a self-recorded dataset shows its holes; it is not
    the coverage ledger.
    """
    from antlia.history import attempts

    return _as_frame(attempts.read(storage.root(store), symbol=symbol, table=table), frame)

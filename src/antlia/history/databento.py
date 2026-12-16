"""Databento OPRA history: option contracts and option ticks, billed per byte.

The first priced source. Everything here follows from two facts: **a request
costs money**, and **a day of ticks does not fit in memory**.

## What it serves

| antlia table | Databento schema | one request |
|---|---|---|
| `option_contract` | `definition` | every `<SYMBOL>.OPT` contract listed on one UTC day |
| `option_trade_quote` | `tcbbo` | one universe, one New York day |
| `option_quote_tick` | `cmbp-1` | one universe, one New York day |
| `option_quote_1s` | `cbbo-1s` | one universe, one New York day |

Dataset `OPRA.PILLAR`. Tick data is packet capture only from 2023-03-28;
before that Databento built it from subsampled data, so `earliest()` stops
there. It fills none of `option_eod`, `equity_eod` or `expirations`: those
would be different things under the same name (antlia.md, "Source parity").

## The universe

A tick table is asked for a universe, not a whole chain: on session D, the
contracts in `option_contract` for D with `max_dte` (60) days or fewer to
expiry and a strike within `band` (15%) of the newest `equity_eod` close
before D. Both are read from the store and never fetched here -- `plan` for a
tick table needs them held first, and says which is missing. The universe is
the ledger scope (`dte60-k15:<hash of the OCC list>`), so a wider universe on
the same day is a new request, not one the ledger calls covered.

## Spending

Every request is priced first with `metadata.get_cost`, which is free. A fill
runs only within `[databento] budget_usd` and with the plan's estimate
confirmed (`ingest.guard`). Reads never fetch from this source.

Each request is one batch job, billed once and downloadable for 30 days. The
job is written down under `<store>/vendor/databento/jobs/` the moment it is
submitted, and a request whose job exists is never submitted again: a crash
between paying and recording costs a re-download, not a second bill.

## Raw

The job's files stay as downloaded under `<store>/vendor/databento/<job_id>/`,
the one byte-exact copy. `raw/databento/<table>/` holds them decoded: every
record field under DBN's own name and unit (`ts_event` ns, `price` in 1e-9
dollars, `bid_px_00`, `bid_pb_00`), minus padding, plus the request: the OCC
`raw_symbol` (from the job's own symbology), the underlying `symbol`, the
ledger `scope`, and for `option_contract` the `session` asked for.

Facts to re-check with the first key (antlia.md, step 4): whether definitions
for a session sit inside its UTC day, whether `XYZ.OPT` parent symbology works
for OPRA, whether `tcbbo`'s `publisher_id` is the printing venue, and whether
the tick key is unique.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from antlia import auth
from antlia.history import registry
from antlia.history import store as storage
from antlia.history.base import Fetched, HistorySource, Scope
from antlia.history.engine import pa
from antlia.history.errors import IngestFailed, NotCovered, NotEntitled
from antlia.history.types import Window

DATASET = "OPRA.PILLAR"

#: Databento's schema per antlia table.
SCHEMAS: dict[str, str] = {
    "option_contract": "definition",
    "option_trade_quote": "tcbbo",
    "option_quote_tick": "cmbp-1",
    "option_quote_1s": "cbbo-1s",
}

#: Packet capture starts here; before it OPRA.PILLAR is rebuilt from samples.
EARLIEST = dt.date(2023, 3, 28)

#: The universe a tick request takes when none is named.
MAX_DTE = 60
BAND = 0.15

#: How far back the previous close may be (a long weekend plus a holiday).
CLOSE_LOOKBACK_DAYS = 7

#: A batch job can be downloaded again, free, for this long.
JOB_LIFE = dt.timedelta(days=30)

#: How long `fetch` waits for a job, seconds. A timeout is a transient
#: failure: the job record stays, and the next fill picks the job up.
ENV_WAIT = "ANTLIA_DATABENTO_WAIT"
WAIT_SECONDS = 3600.0
POLL_SECONDS = 5.0

#: Records per decoded batch. Bounds memory, not the size of a write.
BATCH_ROWS = 500_000

#: DBN's "no value" markers. Mapped to NULL at read time; raw keeps them.
UNDEF_PRICE = 9223372036854775807
UNDEF_TIMESTAMP = 18446744073709551615
UNDEF_I32 = 2147483647

#: `OPRA.PILLAR` publisher id -> venue MIC, from `databento.Publisher`
#: (0.93.0). Written out rather than imported so that reading the store needs
#: no vendor SDK; a test holds it to the SDK's enum. `OPRA` is the
#: consolidated feed itself.
VENUES: dict[int, str] = {
    20: "AMXO",
    21: "XBOX",
    22: "XCBO",
    23: "EMLD",
    24: "EDGO",
    25: "GMNI",
    26: "XISX",
    27: "MCRY",
    28: "XMIO",
    29: "ARCO",
    30: "OPRA",
    31: "MPRL",
    32: "XNDQ",
    33: "XBXO",
    34: "C2OX",
    35: "XPHL",
    36: "BATO",
    37: "MXOP",
    61: "SPHR",
    108: "MXTO",
    109: "IEXO",
}

_NY = ZoneInfo("America/New_York")

#: Record fields that carry nothing: struct padding and the record length.
_SKIP = ("length",)


@dataclass(frozen=True, slots=True)
class Job(Scope):
    """A scope that knows what a Databento request needs beyond its key.

    `symbols` is the universe's OCC list (empty for `option_contract`, which
    asks for the parent). `store` is where the job's files go: `fetch` is not
    told the store root, and the files belong beside the store they fill.
    """

    symbols: tuple[str, ...] = ()
    store: Path | None = None


def universe_key(occs: Sequence[str], max_dte: int, band: float, min_dte: int | None) -> str:
    """The ledger scope for a universe: readable tag, then a hash of the list."""
    tag = f"dte{max_dte}-k{round(band * 100)}"
    if min_dte is not None:
        tag += f"-min{min_dte}"
    digest = hashlib.sha1("\n".join(sorted(occs)).encode()).hexdigest()[:8]
    return f"{tag}:{digest}"


def _venue(column: str) -> str:
    whens = " ".join(f"WHEN {pid} THEN '{mic}'" for pid, mic in VENUES.items())
    return f'CASE "{column}" {whens} END'


def _price(column: str) -> str:
    return f'NULLIF("{column}", {UNDEF_PRICE}) / 1e9'


def _instant(column: str) -> str:
    return f'make_timestamp(("{column}" // 1000)::BIGINT)::TIMESTAMPTZ'


#: Identity from the OCC symbol, the same for every table (C3/C12): root
#: padded to 6, YYMMDD, C/P, strike x 1000 in 8 digits.
_OCC = {
    "symbol": '"symbol"',
    "expiration": "strptime(substr(\"raw_symbol\", 7, 6), '%y%m%d')::DATE",
    "strike": 'CAST(substr("raw_symbol", 14, 8) AS BIGINT) / 1000.0',
    "right": 'substr("raw_symbol", 13, 1)',
    "root": 'trim(substr("raw_symbol", 1, 6))',
}

_TS = _instant("ts_event")

_TICK = {
    "date": f"({_TS} AT TIME ZONE 'America/New_York')::DATE",
    **_OCC,
    "scope": '"scope"',
    "ts": _TS,
    "ts_ns": '"ts_event"::BIGINT',
    "ts_recv": f'CASE WHEN "ts_recv" = {UNDEF_TIMESTAMP} THEN NULL ELSE {_instant("ts_recv")} END',
}


def _side(px: str, sz: str, pb: str, name: str) -> dict[str, str]:
    """One side of the NBBO: a side with no price has no size and no venue."""
    missing = f'"{px}" = {UNDEF_PRICE}'
    return {
        name: _price(px),
        f"{name}_size": f'CASE WHEN {missing} THEN NULL ELSE "{sz}"::BIGINT END',
        f"{name}_venue": f"CASE WHEN {missing} THEN NULL ELSE {_venue(pb)} END",
    }


_NBBO = {
    **_side("bid_px_00", "bid_sz_00", "bid_pb_00", "bid"),
    **_side("ask_px_00", "ask_sz_00", "ask_pb_00", "ask"),
}


def _order(mapping: dict[str, str], names: Sequence[str]) -> dict[str, str]:
    return {n: mapping[n] for n in names}


class DatabentoHistory(HistorySource):
    name = "databento"
    auth_source = "databento"
    extra = "databento"
    package = "databento"
    tables = frozenset(SCHEMAS)
    #: One request is one session.
    max_span_days = 1
    #: Databento states no concurrency limit for batch; two keeps a fill
    #: from submitting a week of jobs before the first estimate is checked.
    max_workers = 2
    priced = True

    def __init__(self, *, wait: float | None = None, poll: float = POLL_SECONDS) -> None:
        self._wait_seconds = wait
        self._poll = poll

    # -- what this source may be asked for --------------------------------

    def earliest(self, table: str) -> dt.date | None:
        return EARLIEST

    def latest(self, table: str) -> dt.date | None:
        """Yesterday in New York: a clock rule, so planning never calls the vendor.

        A read and `coverage()` plan too, and must open no session. Whether
        Databento has actually finished a day is checked where money is
        about to move: `fetch` refuses a day past `get_dataset_range` (C8)
        before submitting anything, and the day stays unsettled.
        """
        return dt.datetime.now(_NY).date() - dt.timedelta(days=1)

    def available_until(self) -> dt.datetime:
        """The end of what Databento holds, from its free dataset range."""
        answer = self._call(lambda c: c.metadata.get_dataset_range(dataset=DATASET))
        return _parse_instant(str(answer["end"]))

    # -- planning ---------------------------------------------------------

    def scopes(self, table: str, symbol: str, window: Window, **options: Any) -> list[Scope]:
        base = Path(options["store"]) if options.get("store") is not None else storage.root()
        if table == "option_contract":
            return [Job(store=base)]
        max_dte = int(options.get("max_dte") or MAX_DTE)
        min_dte = options.get("min_dte")
        min_dte = None if min_dte is None else int(min_dte)
        band = float(options.get("band") or BAND)
        out: list[Scope] = []
        for chunk in window.chunks(1):
            day = chunk.start
            occs = self.universe(symbol, day, base, max_dte=max_dte, band=band, min_dte=min_dte)
            out.append(
                Job(
                    key=universe_key(occs, max_dte, band, min_dte),
                    bound=Window(day, day),
                    symbols=tuple(occs),
                    store=base,
                )
            )
        return out

    def universe(
        self,
        symbol: str,
        day: dt.date,
        base: Path,
        *,
        max_dte: int = MAX_DTE,
        band: float = BAND,
        min_dte: int | None = None,
    ) -> list[str]:
        """The OCC symbols to ask for on `day`: chosen before the day starts.

        From the store only. `option_contract` for the day and a previous
        close must be held; `NotCovered` names the one that is not.
        """
        # Imported here: `reads` imports the registry, which lazily imports
        # this module, and a module-level import would be a cycle.
        from antlia.history import reads

        listed = reads.option_contract(symbol, day, day, source=self.name, store=base, fetch=False)
        if listed.num_rows == 0:
            return []
        start = day - dt.timedelta(days=CLOSE_LOOKBACK_DAYS)
        before = day - dt.timedelta(days=1)
        bars = reads.equity_eod(symbol, start, before, store=base, fetch=False)
        closes = [
            (d, c)
            for d, c in zip(
                bars.column("date").to_pylist(), bars.column("close").to_pylist(), strict=True
            )
            if c is not None and c > 0
        ]
        if not closes:
            raise NotCovered(
                "equity_eod",
                symbol,
                [Window(start, before)],
                registry.default("equity_eod"),
                fix=f"antlia history fill equity_eod {symbol} --start {start} --end {before} "
                "(no close before the session to centre the strikes on)",
            )
        close = max(closes)[1]
        chosen: set[str] = set()
        for occ, expiration, strike in zip(
            listed.column("occ").to_pylist(),
            listed.column("expiration").to_pylist(),
            listed.column("strike").to_pylist(),
            strict=True,
        ):
            dte = (expiration - day).days
            if dte > max_dte or (min_dte is not None and dte < min_dte):
                continue
            if abs(strike / close - 1) > band:
                continue
            chosen.add(occ)
        return sorted(chosen)

    def request(self, table: str, symbol: str, window: Window, scope: Scope) -> dict[str, Any]:
        """The exact batch request for one unit of work. Compared to find a job."""
        day = window.start
        if table == "option_contract":
            # Definitions for a session are published around the start of the
            # UTC day it is in (check with the first key).
            start = dt.datetime.combine(day, dt.time(), dt.UTC)
            end = start + dt.timedelta(days=1)
            symbols: list[str] = [f"{symbol}.OPT"]
            stype_in = "parent"
        else:
            # The New York day, so every row's `date` is the session asked for.
            start = dt.datetime.combine(day, dt.time(), _NY).astimezone(dt.UTC)
            end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), _NY).astimezone(dt.UTC)
            symbols = list(scope.symbols) if isinstance(scope, Job) else []
            stype_in = "raw_symbol"
        return {
            "dataset": DATASET,
            "schema": SCHEMAS[table],
            "symbols": symbols,
            "stype_in": stype_in,
            "stype_out": "instrument_id",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "encoding": "dbn",
            "compression": "zstd",
            "split_duration": "day",
        }

    # -- spending ---------------------------------------------------------

    def cost(self, table: str, symbol: str, window: Window, scope: Scope) -> float:
        req = self.request(table, symbol, window, scope)
        if not req["symbols"]:
            return 0.0
        return float(
            self._call(
                lambda c: c.metadata.get_cost(
                    dataset=req["dataset"],
                    start=req["start"],
                    end=req["end"],
                    symbols=req["symbols"],
                    schema=req["schema"],
                    stype_in=req["stype_in"],
                )
            )
        )

    def budget(self) -> float | None:
        """`[databento] budget_usd`. None -- no spending -- when unset or unreadable."""
        try:
            value = auth.credential(self.auth_source or self.name).get("budget_usd")
        except Exception:
            return None
        return None if value is None else float(value)

    # -- fetching ---------------------------------------------------------

    def fetch(self, table: str, symbol: str, window: Window, scope: Scope) -> Fetched | None:
        if table not in SCHEMAS:
            raise IngestFailed(self.name, f"{self.name} cannot serve table {table!r}")
        req = self.request(table, symbol, window, scope)
        if not req["symbols"]:
            # An empty universe (a weekend, a holiday): nothing to buy.
            return None
        until = self.available_until()
        if _parse_instant(req["end"]) > until:
            # Not finished at Databento yet. Transient, so nothing settles,
            # and nothing has been submitted or paid for.
            raise IngestFailed(
                self.name,
                f"{DATASET} holds data up to {until.isoformat()}; {window.start} is not "
                "complete yet. Fill it again later.",
            )
        base = scope.store if isinstance(scope, Job) and scope.store else storage.root()
        estimate = self.cost(table, symbol, window, scope)
        job_id = self.job(base, req)
        details = self.wait(job_id)
        vendor = vendor_dir(base)
        files = self._call(lambda c: c.batch.download(job_id=job_id, output_dir=vendor))
        dbn = sorted(Path(f) for f in files if str(f).endswith((".dbn", ".dbn.zst")))
        reader = decode(
            dbn,
            symbol=symbol,
            scope=scope.key,
            session=window.start.isoformat() if table == "option_contract" else None,
        )
        detail = {
            "job_id": job_id,
            "estimate_usd": round(estimate, 2),
            "cost_usd": details.get("cost_usd"),
        }
        return Fetched(reader, detail)

    def job(self, base: Path, req: dict[str, Any]) -> str:
        """The job for `req`: one already paid for if there is one, else a new one."""
        now = dt.datetime.now(dt.UTC)
        for record in jobs(base):
            submitted = _parse_instant(record["submitted_at"])
            if record.get("request") == req and now - submitted < JOB_LIFE:
                return str(record["job_id"])
        listed = self._call(
            lambda c: c.batch.list_jobs(
                states="received,queued,processing,done", since=(now - JOB_LIFE).isoformat()
            )
        )
        for found in listed or []:
            if _same_job(found, req):
                write_job(base, str(found["id"]), req, submitted=now)
                return str(found["id"])
        submitted = self._call(lambda c: c.batch.submit_job(**req))
        job_id = str(submitted["id"])
        # Before anything else: a crash after this line finds the job by id.
        write_job(base, job_id, req, submitted=now)
        return job_id

    def wait(self, job_id: str) -> dict[str, Any]:
        """Poll until the job is done. Its details, which carry `cost_usd`."""
        limit = self._wait_seconds
        if limit is None:
            limit = float(os.environ.get(ENV_WAIT, WAIT_SECONDS))
        deadline = time.monotonic() + limit
        while True:
            details: dict[str, Any] = self._call(lambda c: c.batch.get_job_details(job_id=job_id))
            state = str(details.get("state", ""))
            if state == "done":
                return details
            if state == "expired":
                raise IngestFailed(
                    self.name, f"batch job {job_id} has expired; its download window is over"
                )
            if time.monotonic() >= deadline:
                raise IngestFailed(
                    self.name,
                    f"batch job {job_id} is still {state or 'pending'} after {limit:.0f}s; "
                    "it is recorded, and the next fill resumes it without paying again",
                )
            time.sleep(self._poll)

    def _call(self, fn: Any) -> Any:
        """One vendor request, paced by `auth`'s shared limiter, and classified."""
        limiter = auth.limiter(self.auth_source or self.name)
        limiter.acquire()
        with auth.session(self.auth_source or self.name) as client:
            try:
                return fn(client)
            except (IngestFailed, NotEntitled):
                raise
            except Exception as exc:
                status = getattr(exc, "http_status", None)
                if status == 403:
                    raise NotEntitled(self.name, str(exc)) from exc
                raise IngestFailed(self.name, f"{type(exc).__name__}: {exc}") from exc

    # -- normalisation, at read time --------------------------------------

    def projection(self, table: str) -> dict[str, str]:
        if table == "option_contract":
            return {
                "date": 'CAST("session" AS DATE)',
                **_OCC,
                "occ": '"raw_symbol"',
                "multiplier": f'NULLIF("contract_multiplier", {UNDEF_I32})::BIGINT',
                "tick_size": _price("min_price_increment"),
                "venue": _venue("publisher_id"),
            }
        if table == "option_trade_quote":
            return {
                **_TICK,
                "price": _price("price"),
                "size": '"size"::BIGINT',
                "venue": _venue("publisher_id"),
                **_NBBO,
            }
        if table in ("option_quote_tick", "option_quote_1s"):
            return {**_TICK, **_NBBO}
        raise KeyError(f"{self.name} has no projection for {table!r}")

    # -- doctor -----------------------------------------------------------

    def verify(self) -> str:
        answer = self._call(lambda c: c.metadata.get_dataset_range(dataset=DATASET))
        return f"{DATASET}: {answer.get('start')} .. {answer.get('end')}"


# -- the vendor folder (C2, C7) -------------------------------------------


def vendor_dir(base: Path) -> Path:
    """Where downloaded jobs live: outside `raw/`, which is table-shaped."""
    return base / "vendor" / "databento"


def jobs_dir(base: Path) -> Path:
    return vendor_dir(base) / "jobs"


def write_job(base: Path, job_id: str, req: dict[str, Any], *, submitted: dt.datetime) -> None:
    """Record a job the moment it exists: staged, then renamed."""
    directory = jobs_dir(base)
    directory.mkdir(parents=True, exist_ok=True)
    record = {"job_id": job_id, "submitted_at": submitted.isoformat(), "request": req}
    target = directory / f"{job_id}.json"
    temp = directory / f".{job_id}.json.tmp"
    temp.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
    os.replace(temp, target)


def jobs(base: Path) -> list[dict[str, Any]]:
    """Every job record, oldest name first. A torn record is skipped."""
    out = []
    for path in sorted(jobs_dir(base).glob("*.json")):
        try:
            out.append(json.loads(path.read_text()))
        except (OSError, ValueError):
            continue
    return out


def _same_job(found: dict[str, Any], req: dict[str, Any]) -> bool:
    """Whether a job Databento lists is exactly this request."""
    for name in ("dataset", "schema", "stype_in"):
        if str(found.get(name)) != str(req[name]):
            return False
    symbols = found.get("symbols")
    if isinstance(symbols, str):
        symbols = symbols.split(",")
    if sorted(str(s).strip() for s in symbols or []) != sorted(req["symbols"]):
        return False
    try:
        return _parse_instant(str(found["start"])) == _parse_instant(req["start"]) and (
            _parse_instant(str(found["end"])) == _parse_instant(req["end"])
        )
    except (KeyError, ValueError):
        return False


def _parse_instant(text: str) -> dt.datetime:
    """An ISO instant, tolerating `Z` and nanosecond fractions."""
    text = text.strip().replace("Z", "+00:00")
    if "." in text:
        head, rest = text.split(".", 1)
        digits = "".join(ch for ch in rest if ch.isdigit())
        zone = rest[len(digits) :]
        text = f"{head}.{digits[:6].ljust(6, '0')}{zone}"
    value = dt.datetime.fromisoformat(text)
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


# -- decoding (C5) ---------------------------------------------------------


def decode(
    files: Sequence[Path],
    *,
    symbol: str,
    scope: str,
    session: str | None = None,
    batch_rows: int = BATCH_ROWS,
) -> pa.RecordBatchReader | None:
    """DBN files as a stream of Arrow batches, in the vendor's order.

    Every record field under its DBN name, minus padding; plus `raw_symbol`
    from the file's own symbology when the record does not carry it, and the
    request's `symbol`, `scope` and (for definitions) `session`. None when the
    files hold no record.
    """
    batches = _batches(files, symbol=symbol, scope=scope, session=session, rows=batch_rows)
    first = next(batches, None)
    if first is None:
        return None
    return pa.RecordBatchReader.from_batches(first.schema, chain([first], batches))


def _batches(
    files: Sequence[Path], *, symbol: str, scope: str, session: str | None, rows: int
) -> Iterator[pa.RecordBatch]:
    import databento

    for path in files:
        dbn = databento.DBNStore.from_file(path)
        names = _symbology(dbn.metadata.mappings)
        for array in dbn.to_ndarray(count=rows):
            if len(array) == 0:
                continue
            yield _batch(array, names, symbol=symbol, scope=scope, session=session)


def _symbology(mappings: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[int, str]:
    """instrument_id -> OCC symbol, from the job's own symbology (one day)."""
    out: dict[int, str] = {}
    for raw, intervals in (mappings or {}).items():
        for interval in intervals:
            value = str(interval.get("symbol", ""))
            if value.isdigit():
                out[int(value)] = raw
    return out


def _batch(
    array: Any, names: dict[int, str], *, symbol: str, scope: str, session: str | None
) -> pa.RecordBatch:
    columns: dict[str, pa.Array] = {}
    for field in array.dtype.names:
        if field in _SKIP or field.startswith("_reserved"):
            continue
        values = array[field]
        if values.dtype.kind == "S":
            columns[field] = pa.array(values.astype("U").tolist(), pa.string())
        else:
            columns[field] = pa.array(values)
    size = len(array)
    if "raw_symbol" not in columns:
        ids = array["instrument_id"].tolist()
        columns["raw_symbol"] = pa.array([names.get(int(i)) for i in ids], pa.string())
    columns["symbol"] = pa.array([symbol] * size, pa.string())
    columns["scope"] = pa.array([scope] * size, pa.string())
    if session is not None:
        columns["session"] = pa.array([session] * size, pa.string())
    return pa.RecordBatch.from_pydict(columns)

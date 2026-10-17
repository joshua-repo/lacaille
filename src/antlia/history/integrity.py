"""Is the store telling the truth about itself?

**This is integrity, not quality.** The distinction is the one CLAUDE.md draws
and it is load-bearing: whether a bid is crossed or a mid sits below intrinsic
is a *judgement*, and baking one researcher's rule into everybody's data is
exactly what this layer refuses to do. Whether a Parquet file is readable,
whether the ledger's account of what was fetched matches what is on disk, and
whether a killed process left rubbish behind are *facts*, and they are antlia's
problem because nothing else can see them.

Three things go wrong, and they are found differently:

- **An unreadable file.** The worst of the three, because of how the reader
  works: it unions the whole glob to align schemas, so one truncated file makes
  *every* date in that table unreadable, not just its own. A store with one bad
  file is a store with no data. `store.write` stages and renames so this cannot
  happen going forward; this finds the damage from before it did, and from
  anything that corrupts a file underneath us.
- **A leaked staging directory.** A write killed between `mkdir` and the rename
  leaves one. Harmless -- it is outside the read glob -- but it is disk, and it
  is evidence of the kill.
- **An expiration listing older than the data beside it.** An option plan
  divides work by that listing, so a store holding sessions the listing has
  never seen was planned against a chain that did not yet exist. `coverage()`
  reports this per window; this finds it across the whole store, without being
  asked about a particular one.
- **A count mismatch.** The ledger says how many rows each request wrote; the
  store says how many it holds. They should agree exactly, and the direction of
  a disagreement says what happened: *store < ledger* means rows were recorded
  and then lost; *store > ledger* means rows were written and never recorded,
  which is what a `SIGTERM` between the write and the flush produces.

- **An uncommitted write**, in a store with an epoch: files nobody named,
  which is what a kill between the write and the ledger flush leaves. No read
  ever opened them, so deleting them loses nothing a reader saw. Without an
  epoch the same files are read, and show as the old "never recorded"
  mismatch instead.

Counts are compared per write where a write is committed -- exact, and a
re-fetch cannot leave a mismatch behind -- and per symbol, against the
ledger's entries without a write id, for files from before write ids.

The unreadable, the leaked and the uncommitted can be repaired here. A
mismatch is repaired by re-fetching with `fill(refresh=True)`, because only
the vendor knows what should be there.
"""

from __future__ import annotations

import datetime as dt
import shutil
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from antlia.history import ledger, store
from antlia.history.engine import pq
from antlia.history.errors import HistoryError
from antlia.history.types import TABLES

UNREADABLE = "unreadable"
LEAKED = "leaked"
MISMATCH = "mismatch"
STALE = "stale"
UNCOMMITTED = "uncommitted"

#: How old an uncommitted file must be before it is called abandoned. A fill's
#: pending batch flushes when the *next* request lands, so its age is the
#: flush interval plus one request, and a request can take minutes.
GRACE = dt.timedelta(hours=1)

#: How long the store must have been still before `begin_epoch` trusts that
#: nothing is writing to it.
QUIET = dt.timedelta(minutes=10)


class Busy(HistoryError):
    """The epoch was refused: something may still be writing, or it is set."""


@dataclass(frozen=True, slots=True)
class Problem:
    """One thing wrong with the store."""

    kind: str
    detail: str
    #: The file or directory to act on, when there is one.
    path: Path | None = None
    #: What a caller should run when `repair` cannot fix it itself.
    advice: str = ""

    @property
    def repairable(self) -> bool:
        return self.kind in {UNREADABLE, LEAKED, UNCOMMITTED}

    def __str__(self) -> str:
        tail = f"  -- {self.advice}" if self.advice else ""
        return f"{self.kind:<11} {self.detail}{tail}"


def _files(base: Path, source: str | None) -> list[Path]:
    """Every Parquet file a read could open. The logs are never source-scoped."""
    raw = (base / "raw" / source) if source else (base / "raw")
    found = sorted(raw.rglob("*.parquet")) if raw.exists() else []
    logs = (store.ledger_dir(base), store.commits_dir(base))
    return found + [p for d in logs for p in sorted(d.glob("*.parquet"))]


def check(base: Path, source: str | None = None) -> list[Problem]:
    """Everything wrong with the store, most damaging first."""
    found: list[Problem] = []
    #: Rows per readable raw file, from the footer just read.
    held: dict[Path, int] = {}

    for path in _files(base, source):
        try:
            # Reads the footer only, which is precisely the part a truncated
            # write is missing.
            meta = pq.read_metadata(path)
        except Exception as exc:
            found.append(
                Problem(
                    UNREADABLE,
                    f"{path} ({type(exc).__name__})",
                    path,
                    "quarantine it with --repair, then re-fetch with fill --refresh",
                )
            )
            continue
        if base / "raw" in path.parents:
            held[path] = meta.num_rows

    staging = store.staging_dir(base)
    if staging.exists():
        for leftover in sorted(p for p in staging.iterdir() if p.is_dir()):
            found.append(
                Problem(LEAKED, f"{leftover} (a write was killed before its rename)", leftover)
            )

    names = store.committed(base)
    found.extend(_uncommitted(base, held, names))
    found.extend(_listings(base, source))
    found.extend(_writes(base, source, held, names))
    found.extend(_counts(base, source, held, names))
    # Unreadable first: nothing else can be trusted while one is present.
    order = {UNREADABLE: 0, MISMATCH: 1, STALE: 2, UNCOMMITTED: 3, LEAKED: 4}
    return sorted(found, key=lambda p: order.get(p.kind, 9))


def _listings(base: Path, source: str | None) -> list[Problem]:
    """Symbols whose option data is newer than the listing it was planned from.

    Not repairable here, and deliberately not repaired silently: refreshing the
    listing is a vendor call, and `check` does not make those.
    """
    out: list[Problem] = []
    for name in store.sources(base):
        if source and name != source:
            continue
        for symbol in ledger.symbols(base, name, "option_eod"):
            held = ledger.windows(base, name, "option_eod", symbol)
            newest = max((w.end for w in held), default=None)
            if newest is None:
                continue
            listed = ledger.listed_at(base, name, symbol)
            if listed is not None and listed >= newest:
                continue
            when = f"last fetched {listed}" if listed else "never fetched"
            out.append(
                Problem(
                    STALE,
                    f"{name}:option_eod {symbol}: sessions held through {newest}, "
                    f"but the expiration listing was {when}",
                    None,
                    f"refresh it: antlia history fill option_eod {symbol} --start ... --end ...",
                )
            )
    return out


def _legacy(path: Path, names: dict[str, store.Commit], cut: dt.datetime | None) -> bool:
    """A file from before write ids: uncommitted, and read anyway."""
    write = store.write_id(path)
    if write in names:
        return False
    if cut is None:
        return True
    stamped = store.written_at(write)
    return stamped is not None and stamped < cut


def _uncommitted(
    base: Path, held: dict[Path, int], names: dict[str, store.Commit]
) -> list[Problem]:
    """Files after the epoch nobody named, old enough to be abandoned."""
    cut = store.epoch(base)
    if cut is None:
        return []
    young = dt.datetime.now(dt.UTC) - GRACE
    out: list[Problem] = []
    for path in held:
        if store.write_id(path) in names or _legacy(path, names, cut):
            continue
        if dt.datetime.fromtimestamp(path.stat().st_mtime, dt.UTC) > young:
            continue
        out.append(
            Problem(
                UNCOMMITTED,
                f"{path} (written, never committed; no read has seen it)",
                path,
            )
        )
    return out


def _writes(
    base: Path, source: str | None, held: dict[Path, int], names: dict[str, store.Commit]
) -> list[Problem]:
    """Each committed write's rows against the rows its files hold."""
    on_disk: dict[str, int] = defaultdict(int)
    for path, rows in held.items():
        on_disk[store.write_id(path)] += rows
    out: list[Problem] = []
    for write, named in sorted(names.items()):
        if source and named.source != source:
            continue
        have = on_disk.get(write, 0)
        if have == named.rows:
            continue
        direction = "lost since it was recorded" if have < named.rows else "never recorded"
        out.append(
            Problem(
                MISMATCH,
                f"{named.source}:{named.table} {named.symbol} write {write}: "
                f"store {have} rows, ledger {named.rows} ({direction})",
                None,
                f"re-fetch: antlia history fill {named.table} {named.symbol} "
                f"--start ... --end ... --refresh",
            )
        )
    return out


def _counts(
    base: Path, source: str | None, held: dict[Path, int], names: dict[str, store.Commit]
) -> list[Problem]:
    """Files from before write ids against the ledger entries without one.

    Per source, table and symbol, because that is all an old entry can say.
    """
    from antlia.history import registry

    cut = store.epoch(base)
    out: list[Problem] = []
    for name in store.sources(base):
        if source and name != source:
            continue
        try:
            adapter = registry.get(name)
        except Exception:
            # A store written by an adapter this install does not have is not
            # a defect; it just cannot be counted without the projection.
            continue
        for table_name, spec in TABLES.items():
            directory = store.table_dir(base, name, table_name)
            old = [p for p in held if directory in p.parents and _legacy(p, names, cut)]
            for symbol in ledger.symbols(base, name, table_name):
                claimed = ledger.rows_for(base, name, table_name, symbol, legacy=True)
                if not old:
                    count = 0
                else:
                    try:
                        count = store.read(
                            base,
                            name,
                            spec,
                            adapter.projection(table_name),
                            where=[f'"{spec.subject}" = ?'],
                            params=[symbol],
                            latest=False,
                            files=old,
                        ).num_rows
                    except Exception as exc:
                        out.append(
                            Problem(UNREADABLE, f"{name}:{table_name} {symbol}: {exc}", None)
                        )
                        continue
                if count == claimed:
                    continue
                direction = "lost since it was recorded" if count < claimed else "never recorded"
                out.append(
                    Problem(
                        MISMATCH,
                        f"{name}:{table_name} {symbol}: store {count} rows, ledger {claimed} "
                        f"({direction})",
                        None,
                        f"re-fetch: antlia history fill {table_name} {symbol} "
                        f"--start ... --end ... --refresh",
                    )
                )
    return out


def repair(base: Path, problems: list[Problem]) -> list[str]:
    """Fix what can be fixed here. Returns what was done, in order.

    An unreadable file is **quarantined, never deleted**: it is the only copy
    of whatever the vendor said, and a file this code cannot read is not
    necessarily a file nothing can. Moving it out of the glob is what unblocks
    reads; deciding it is worthless is not this function's call.
    """
    done: list[str] = []
    for problem in problems:
        if problem.path is None:
            continue
        if problem.kind == UNREADABLE:
            target = store.quarantine_dir(base) / problem.path.relative_to(base)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(problem.path), str(target))
            done.append(f"quarantined {problem.path} -> {target}")
        elif problem.kind == LEAKED:
            shutil.rmtree(problem.path, ignore_errors=True)
            done.append(f"removed {problem.path}")
        elif problem.kind == UNCOMMITTED:
            # Deleted, not quarantined: unlike an unreadable file this was
            # never the store's copy of anything -- no read could open it, and
            # the ledger still calls its window missing, so a fill re-fetches.
            problem.path.unlink(missing_ok=True)
            done.append(f"deleted {problem.path}")
    return done


def begin_epoch(base: Path, *, quiet: dt.timedelta = QUIET) -> dt.datetime:
    """Start reading only committed writes. Returns the epoch it set.

    Refused while anything might still be writing: a staging directory, or a
    file under `raw/`, the ledger or `commits/` changed within `quiet`. A writer
    running code from before write ids would go on writing files nobody
    commits -- invisible from now on, and wasted.
    """
    if store.epoch(base) is not None:
        raise Busy(f"the epoch is already set: {store.epoch(base)}")
    staging = store.staging_dir(base)
    if staging.exists() and any(staging.iterdir()):
        raise Busy(f"a write is in staging ({staging}); stop every writer, or check --repair")
    now = dt.datetime.now(dt.UTC)
    since = (now - quiet).timestamp()
    for tree in (base / "raw", store.ledger_dir(base), store.commits_dir(base)):
        if not tree.exists():
            continue
        for path in tree.rglob("*"):
            if path.is_file() and path.stat().st_mtime > since:
                raise Busy(f"{path} changed in the last {quiet}; stop every writer and wait it out")
    store.write_epoch(base, now)
    return now

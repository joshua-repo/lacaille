"""The page's data: one payload, baked into a snapshot or served live.

`pictor calendar` writes it into a file once (`served: false`); `pictor serve`
bakes the same shape and keeps it current. Every section is read, never
written, and a section that cannot be read carries `error` while the rest of
the page still renders.

Sources, each read where it lives (root rule 9): antlia's store through
`history.holdings()` and `history.recordings()`, fills from the event log,
vela's runs folder through `publish.runs`. Nothing here opens a broker or
vendor session.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path
from typing import Any

from antlia import eventlog
from pictor import browse, status
from pictor.publish.runs import Run, RunError, default_root, discover, trading_pnl

#: How far back the Recent pane looks for fills.
FILLS_WINDOW = dt.timedelta(days=30)
FILLS_SHOWN = 50


def display_path(path: Path) -> str:
    """`~/...` rather than the absolute path: a snapshot gets passed around."""
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(path)


def antlia_section(*, store: str | Path | None = None, now: dt.datetime | None = None) -> dict:
    now = now or dt.datetime.now(dt.UTC)
    section: dict[str, Any] = {"holdings": [], "recordings": [], "fills": []}
    try:
        from antlia import history

        section["store"] = display_path(Path(history.path(store)))
        section["holdings"] = [
            {
                "source": h.source,
                "table": h.table,
                "symbol": h.symbol,
                "held": [[w.start.isoformat(), w.end.isoformat()] for w in h.held],
                "denied": [[w.start.isoformat(), w.end.isoformat()] for w in h.denied],
                "rows": h.rows,
                "requests": h.requests,
                "last_write": h.last_write.isoformat() if h.last_write else None,
            }
            for h in history.holdings(store=store)
        ]
    except Exception as exc:  # no store, no duckdb: say so, render the rest
        section["error"] = f"{type(exc).__name__}: {exc}"
    section["recordings"] = status.recordings(now - FILLS_WINDOW, store)["latest"]
    section["fills"] = fills(now)
    section["eq"] = guarded(lambda: browse.eq_rows(store=store))
    section["option"] = guarded(lambda: browse.option_rows(store=store))
    return section


def guarded(read: Any) -> dict:
    """One table's answer, or the error that stopped it; the page renders either."""
    try:
        answer: dict = read()
        return answer
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "rows": [], "columns": []}


#: What a page shows before a check has run (a snapshot never runs one).
NOT_CHECKED = {"state": "not checked"}


def integrity(*, store: str | Path | None = None) -> dict:
    """antlia's integrity check, read-only: problems, or clean. Never repairs."""
    from antlia import history

    started = time.monotonic()
    at = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    try:
        problems = history.check(store=store)
    except Exception as exc:
        return {"state": "error", "checked_at": at, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "state": "done",
        "checked_at": at,
        "seconds": round(time.monotonic() - started, 1),
        "problems": [
            {
                "kind": p.kind,
                "detail": p.detail,
                "advice": p.advice,
                "repairable": p.repairable,
                "path": display_path(p.path) if p.path else None,
            }
            for p in problems
        ],
    }


def fills(now: dt.datetime, *, log_dir: Path | None = None) -> list[dict]:
    """`history.fill` and `history.fill_failed` events, newest first."""
    found = [
        {
            "ts": e["ts"],
            "ok": e["kind"] == "history.fill",
            "msg": e.get("msg"),
            **(e.get("data") or {}),
        }
        for e in eventlog.read(now - FILLS_WINDOW, base=log_dir)
        if e.get("kind") in ("history.fill", "history.fill_failed")
    ]
    return found[::-1][:FILLS_SHOWN]


def run_id(run: Run, root: Path) -> str:
    """A run's name relative to the runs root: `aapl/20261024T115900Z`."""
    return run.path.relative_to(root).as_posix()


def run_row(run: Run, root: Path) -> dict:
    """One line of the runs table. A figure vela did not compute stays absent."""
    s = run.summary
    results = s.get("results") or {}
    trades = results.get("trades") or {}
    curve = results.get("curve") or {}
    null = s.get("null")
    return {
        "id": run_id(run, root),
        "run_at": run.run_at.isoformat(),
        "schema": s.get("schema", 0),
        "symbol": (s.get("data") or {}).get("symbol"),
        "start": (s.get("data") or {}).get("start"),
        "end": (s.get("data") or {}).get("end"),
        "strategy": (s.get("strategy") or {}).get("name"),
        "label": ((s.get("invocation") or {}).get("args") or {}).get("label"),
        "trades": trades.get("n"),
        "net": trades.get("total_pnl"),
        "t_stat": trades.get("t_stat"),
        "excess": curve.get("excess_return"),
        "sharpe": curve.get("sharpe"),
        "null_net": ((null or {}).get("trades") or {}).get("total_pnl"),
        "studies": [k for k in ("quality", "envelope", "breakeven") if k in s],
    }


def vela_section(root: Path | None = None) -> dict:
    root = Path(root or default_root()).expanduser()
    section: dict[str, Any] = {"root": display_path(root), "runs": [], "skipped": 0}
    try:
        found, section["skipped"] = discover(root)
    except (RunError, OSError, ValueError, KeyError) as exc:
        section["error"] = f"{type(exc).__name__}: {exc}"
        return section
    singles: list[Run] = []
    cells: dict[Path, list[Run]] = {}
    for r in found:
        folder = r.path.parent.parent
        if r.path.parent.name == "cells" and (folder / "combo.json").is_file():
            cells.setdefault(folder, []).append(r)
        else:
            singles.append(r)
    section["runs"] = [run_row(r, root) for r in reversed(singles)]
    combos = [combo_row(folder, members, root) for folder, members in cells.items()]
    section["combos"] = sorted(combos, key=lambda c: c["run_at"] or "", reverse=True)
    return section


def _half(half: dict | None) -> dict | None:
    if not half:
        return None
    trades, curve = half.get("trades") or {}, half.get("curve") or {}
    return {
        "trades": trades.get("n"),
        "net": trades.get("total_pnl"),
        "t_stat": trades.get("t_stat"),
        "excess": curve.get("excess_return"),
    }


def combo_row(folder: Path, members: list[Run], root: Path) -> dict:
    """One combo and its cells, in cell order: nothing here is sorted by result."""
    try:
        record = json.loads((folder / "combo.json").read_text())
    except (OSError, ValueError) as exc:
        record = {"error": f"{type(exc).__name__}: {exc}"}
    cells = []
    for run in sorted(members, key=lambda r: (r.summary.get("cell") or {}).get("n", 0)):
        s = run.summary
        split = s.get("split") or {}
        null_split = (s.get("null") or {}).get("split") or {}
        cell = s.get("cell") or {}
        cells.append(
            {
                "n": cell.get("n"),
                "values": cell.get("values") or {},
                "id": run_id(run, root),
                "strategy": (s.get("strategy") or {}).get("name"),
                "in_sample": _half(split.get("in_sample")),
                "out_of_sample": _half(split.get("out_of_sample")),
                "null_in_sample": _half(null_split.get("in_sample")),
                "declined": (s.get("results") or {}).get("declined") or {},
            }
        )
    return {
        "id": folder.relative_to(root).as_posix(),
        "label": record.get("label"),
        "run_at": record.get("run_at"),
        "symbol": (record.get("data") or {}).get("symbol"),
        "count": record.get("count"),
        "axes": record.get("axes") or {},
        "split": record.get("split") or {},
        "config": record.get("config") or {},
        "error": record.get("error"),
        "cells": cells,
    }


def strategy_files() -> list[str]:
    from pictor import jobs

    return jobs.strategy_files()


def run_detail(run_id_: str, root: Path | None = None) -> dict | None:
    """One run's summary and trading-P&L curve, or None for an unknown id.

    The id is matched against the runs root's own listing, never joined into a
    path, so a request cannot reach outside the folder.
    """
    root = Path(root or default_root()).expanduser()
    found, _ = discover(root)
    run = next((r for r in found if run_id(r, root) == run_id_), None)
    if run is None:
        return None
    try:
        pnl = [[d.isoformat(), v] for d, v in trading_pnl(run)]
        pnl_error = None
    except (RunError, OSError, ValueError, KeyError) as exc:
        pnl, pnl_error = [], f"{type(exc).__name__}: {exc}"
    return {"id": run_id_, "summary": run.summary, "pnl": pnl, "pnl_error": pnl_error}


def build(
    *,
    served: bool,
    today: dt.date | None = None,
    watchlist: dict | None = None,
    runs_root: Path | None = None,
    store: str | Path | None = None,
) -> dict:
    return {
        "today": (today or dt.date.today()).isoformat(),
        "served": served,
        "watchlist": watchlist,
        "antlia": antlia_section(store=store),
        "vela": {**vela_section(runs_root), "strategies": strategy_files()},
        "status": status.gather(dt.timedelta(hours=24), runs_root=runs_root, store=store),
        "integrity": NOT_CHECKED,
    }

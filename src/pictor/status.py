"""`pictor status`: every record's home, read in one place (root rule 9).

Reads, and only reads: the event log (`antlia.eventlog`), antlia's recording
attempts (`history.recordings()`), and vela's runs folder. It opens no broker
or vendor session, so it answers when everything else is down -- which is
when it is asked. puppis's journal joins when puppis writes one.

`gather()` returns plain data (the `--json` output, and what a dashboard pane
would read); `cli.py` draws it.
"""

from __future__ import annotations

import datetime as dt
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from antlia import eventlog
from pictor.publish.runs import RunError, default_root, discover

#: How far back a command still running may have started. A recorder is
#: started once and runs for days; a window of 24h must not lose it.
RUNNING_LOOKBACK = dt.timedelta(days=7)
#: Characters of a message that identify a problem. Past this, IBKR's 10091
#: names the contract, and 155 copies would read as 155 problems.
PROBLEM_WIDTH = 100
RUNS_SHOWN = 5
PROBLEM_LEVELS = ("warning", "error", "critical")

Event = dict[str, Any]


def parse_since(text: str) -> dt.timedelta:
    """`90m`, `24h`, `7d`, `30s`."""
    units = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
    try:
        return dt.timedelta(**{units[text[-1]]: float(text[:-1])})
    except (KeyError, IndexError, ValueError):
        raise ValueError(f"--since takes a number and s/m/h/d, like 24h; got {text!r}") from None


def alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def commands(events: Iterable[Event], start: dt.datetime) -> list[Event]:
    """Each `cli.start` with its `cli.end`, newest first.

    A start with no end is `running` while its pid lives and `vanished` after
    (SIGKILL, OOM, a closed laptop). Older starts are kept only while running.
    """
    starts: dict[str, Event] = {}
    ends: dict[str, Event] = {}
    for e in events:
        if e.get("kind") == "cli.start":
            starts[e["session"]] = e
        elif e.get("kind") == "cli.end":
            ends[e["session"]] = e
    rows = []
    for session, s in starts.items():
        row: Event = {
            "session": session,
            "ts": s["ts"],
            "pkg": s.get("pkg"),
            "argv": (s.get("data") or {}).get("argv", []),
            "pid": s.get("pid"),
            "outcome": None,
            "code": None,
            "seconds": None,
        }
        end = ends.get(session)
        if end is not None:
            data = end.get("data") or {}
            row.update(
                outcome=data.get("outcome"), code=data.get("code"), seconds=data.get("seconds")
            )
        else:
            row["outcome"] = "running" if alive(s.get("pid")) else "vanished"
        in_window = dt.datetime.fromisoformat(s["ts"]) >= start
        if in_window or row["outcome"] == "running":
            rows.append(row)
    rows.sort(key=lambda r: r["ts"], reverse=True)
    return rows


def connections(events: Iterable[Event]) -> list[Event]:
    """The latest session event per source and profile."""
    latest: dict[tuple[Any, Any], Event] = {}
    for e in events:
        kind = str(e.get("kind", ""))
        if not kind.startswith(("auth.", "puppis.")):
            continue
        data = e.get("data") or {}
        source = data.get("source") or e.get("pkg")
        latest[(source, data.get("profile"))] = {
            "source": source,
            "profile": data.get("profile"),
            "kind": kind,
            "ts": e["ts"],
            "level": e.get("level"),
            "msg": e.get("msg"),
        }
    return sorted(latest.values(), key=lambda c: c["ts"], reverse=True)


def problems(events: Iterable[Event]) -> list[Event]:
    """WARNING and up, grouped by logger and the head of the message, latest first.

    A command's own end is left out: `commands` already says how it ended.
    """
    groups: dict[tuple[Any, str], Event] = {}
    for e in events:
        if e.get("level") not in PROBLEM_LEVELS or str(e.get("kind", "")).startswith("cli."):
            continue
        head = str(e.get("msg", ""))[:PROBLEM_WIDTH]
        group = groups.setdefault(
            (e.get("logger"), head),
            {"logger": e.get("logger"), "msg": head, "count": 0, "first": e["ts"]},
        )
        group["count"] += 1
        group["last"] = e["ts"]
        group["level"] = e.get("level")
    return sorted(groups.values(), key=lambda g: g["last"], reverse=True)


def recordings(start: dt.datetime, store: str | Path | None = None) -> Event:
    """The recorder's last attempt per symbol and table, and the window's tally."""
    try:
        from antlia import history

        rows = history.recordings(store=store).to_pylist()
    except Exception as exc:  # no store, no duckdb: say so, and show the rest
        return {"error": f"{type(exc).__name__}: {exc}", "latest": []}
    latest: dict[tuple[Any, Any], Event] = {}
    for row in rows:
        key = (row["symbol"], row["table"])
        entry = latest.setdefault(
            key, {"symbol": row["symbol"], "table": row["table"], "tally": {}}
        )
        entry["last"] = row
        if row["scheduled_at"] is not None and row["scheduled_at"] >= start:
            entry["tally"][row["status"]] = entry["tally"].get(row["status"], 0) + 1
    return {"latest": list(latest.values())}


def runs(root: Path | None = None) -> Event:
    """The newest vela runs, newest first."""
    try:
        found, skipped = discover(root or default_root())
    except (RunError, OSError, ValueError, KeyError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "latest": []}
    latest = [
        {"name": r.name, "run_at": r.run_at.isoformat(), "path": str(r.path)}
        for r in reversed(found[-RUNS_SHOWN:])
    ]
    return {"count": len(found), "skipped": skipped, "latest": latest}


def gather(
    since: dt.timedelta,
    *,
    now: dt.datetime | None = None,
    log_dir: Path | None = None,
    runs_root: Path | None = None,
    store: str | Path | None = None,
) -> Event:
    now = now or dt.datetime.now(dt.UTC)
    start = now - since
    events = list(eventlog.read(start - RUNNING_LOOKBACK, now, base=log_dir))
    recent = [e for e in events if dt.datetime.fromisoformat(e["ts"]) >= start]
    return {
        "since": start.isoformat(timespec="seconds"),
        "now": now.isoformat(timespec="seconds"),
        "log": str(log_dir or eventlog.root()),
        "commands": commands(events, start),
        "connections": connections(recent),
        "problems": problems(recent),
        "recordings": recordings(start, store),
        "runs": runs(runs_root),
    }

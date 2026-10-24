"""Jobs from the page: antlia's plan and fill, vela's backtest. Phase 2 of `pictor serve`.

No rendering code here (a contract): this is orchestration, which lives in
pictor for now and moves to a package of its own when it outgrows it (root
`CLAUDE.md`, "Orchestration").

**A job is one of a fixed list of commands**, each with its own validated
fields; the argv is built here, never taken from the browser. It runs as a
subprocess of the console script (`python -m antlia.cli`, `-m vela.run.cli`)
with `LACAILLE_SESSION` set to the job id, so the child's `cli.start` names
the job as its parent and its `cli.end` is the job's outcome in the event log.

The rules that cost money or data:

- **A `fill` needs a confirmed `plan`**: the id of a plan job with the same
  table, symbol, window and max_dte, finished ok in the last 30 minutes.
- **One job at a time.** A second start while one runs is refused (`Busy`).
  A ThetaData session held by a terminal fill fails the job fast, with
  antlia's `SessionBusy` in its output.
- **A backtest never fetches**: vela's `--fetch` is not a field.
- Cancel sends SIGINT, so a fill flushes its ledger on the way out.

The job folder (`LACAILLE_JOBS`, else `~/.lacaille/jobs/<id>/`) holds
`request.json` and `output.log` and nothing else (root rule 9).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from antlia import eventlog

ENV_DIR = "LACAILLE_JOBS"
DEFAULT_DIR = "~/.lacaille/jobs"
#: Where strategy files live (vela Decision 31): the repo's `config/`, from
#: where `pictor serve` was started, unless `LACAILLE_CONFIG` says otherwise.
ENV_CONFIG = "LACAILLE_CONFIG"
#: How long a plan stays good enough to confirm a fill with.
PLAN_FRESH = dt.timedelta(minutes=30)
#: How often a running job's output is checked for growth.
POLL = 0.5
OUTPUT_CHUNK = 64_000

TABLES = ("equity_eod", "option_eod", "split", "dividend", "earnings")
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
LABEL = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")


class JobError(ValueError):
    """A request that names no known job or carries a bad field."""


class Busy(RuntimeError):
    """Another job is running; one at a time."""

    def __init__(self, running: str) -> None:
        super().__init__(f"job {running} is still running; one at a time")
        self.running = running


def root() -> Path:
    return Path(os.environ.get(ENV_DIR) or DEFAULT_DIR).expanduser()


def config_dir() -> Path:
    return Path(os.environ.get(ENV_CONFIG) or Path.cwd() / "config").expanduser()


def strategy_files() -> list[str]:
    """The strategy files a page may run, by name. Never a path from the browser."""
    folder = config_dir()
    if not folder.is_dir():
        return []
    return sorted(p.name for p in folder.glob("*.toml") if p.is_file())


# -- fields ---------------------------------------------------------------------


def _symbol(v: Any) -> str:
    text = str(v or "").strip().upper()
    if not SYMBOL.match(text):
        raise JobError(f"symbol {v!r} is not a ticker")
    return text


def _date(v: Any) -> str:
    try:
        return dt.date.fromisoformat(str(v)).isoformat()
    except ValueError:
        raise JobError(f"{v!r} is not a date (YYYY-MM-DD)") from None


def _number(v: Any, kind: type = float, low: float | None = None, high: float | None = None) -> Any:
    try:
        n = kind(v)
    except (TypeError, ValueError):
        raise JobError(f"{v!r} is not a {kind.__name__}") from None
    if (low is not None and n < low) or (high is not None and n > high):
        raise JobError(f"{n} is outside {low}..{high}")
    return n


def _window(f: dict[str, Any]) -> dict[str, Any]:
    start, end = _date(f.get("start")), _date(f.get("end"))
    if start > end:
        raise JobError(f"start {start} is after end {end}")
    return {"start": start, "end": end}


def _data_fields(f: dict[str, Any]) -> dict[str, Any]:
    table = str(f.get("table") or "")
    if table not in TABLES:
        raise JobError(f"table is one of {', '.join(TABLES)}")
    clean = {"table": table, "symbol": _symbol(f.get("symbol")), **_window(f)}
    if f.get("max_dte") not in (None, ""):
        if table != "option_eod":
            raise JobError("max_dte applies to option_eod only")
        clean["max_dte"] = _number(f["max_dte"], int, 0, 3650)
    return clean


def _backtest_fields(f: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {"symbol": _symbol(f.get("symbol")), **_window(f)}
    clean["max_dte"] = _number(f.get("max_dte", 45), int, 1, 3650)
    right = str(f.get("right") or "P").upper()
    if right not in ("P", "C"):
        raise JobError("right is P or C")
    clean["right"] = right
    for name, low, high in (("moneyness", 0.5, 1.5), ("width", 0.5, 500.0)):
        if f.get(name) not in (None, ""):
            clean[name] = _number(f[name], float, low, high)
    if f.get("iv_rank") not in (None, ""):
        clean["iv_rank"] = _number(f["iv_rank"], float, 0.0, 1.0)
    for flag in ("envelope", "breakeven"):
        clean[flag] = bool(f.get(flag))
    if f.get("label") not in (None, ""):
        label = str(f["label"])
        if not LABEL.match(label):
            raise JobError("label is letters, digits, - and _ (at most 40)")
        clean["label"] = label
    return clean


def _strategy_fields(f: dict[str, Any]) -> dict[str, Any]:
    name = str(f.get("file") or "")
    if name not in strategy_files():
        raise JobError(
            f"file is one of the strategy files in {config_dir()}: {', '.join(strategy_files()) or 'none'}"
        )
    clean: dict[str, Any] = {"file": name}
    for flag in ("envelope", "breakeven"):
        clean[flag] = bool(f.get(flag))
    if f.get("label") not in (None, ""):
        label = str(f["label"])
        if not LABEL.match(label):
            raise JobError("label is letters, digits, - and _ (at most 40)")
        clean["label"] = label
    return clean


def _vela_file(f: dict[str, Any]) -> list[str]:
    argv = [str(config_dir() / f["file"])]
    if "label" in f:
        argv += ["--label", f["label"]]
    argv += [f"--{flag}" for flag in ("envelope", "breakeven") if f.get(flag)]
    return [sys.executable, "-m", "vela.run.cli", *argv]


def _antlia(verb: str, f: dict[str, Any]) -> list[str]:
    argv = ["history", verb, f["table"], f["symbol"], "--start", f["start"], "--end", f["end"]]
    if "max_dte" in f:
        argv += ["--max-dte", str(f["max_dte"])]
    return [sys.executable, "-m", "antlia.cli", *argv]


def _vela(f: dict[str, Any]) -> list[str]:
    argv = [f["symbol"], "--start", f["start"], "--end", f["end"], "--max-dte", str(f["max_dte"])]
    argv += ["--right", f["right"]]
    for name in ("moneyness", "width", "iv_rank", "label"):
        if name in f:
            argv += ["--" + name.replace("_", "-"), str(f[name])]
    argv += [f"--{flag}" for flag in ("envelope", "breakeven") if f.get(flag)]
    return [sys.executable, "-m", "vela.run.cli", *argv]


@dataclass(frozen=True)
class Kind:
    name: str
    title: str
    metered: bool
    clean: Callable[[dict[str, Any]], dict[str, Any]]
    argv: Callable[[dict[str, Any]], list[str]]


KINDS = {
    k.name: k
    for k in (
        Kind("plan", "antlia history plan", False, _data_fields, lambda f: _antlia("plan", f)),
        Kind("fill", "antlia history fill", True, _data_fields, lambda f: _antlia("fill", f)),
        Kind("backtest", "vela", False, _backtest_fields, _vela),
        Kind("strategy", "vela FILE.toml", False, _strategy_fields, _vela_file),
    )
}


# -- the runner -----------------------------------------------------------------


@dataclass
class Job:
    id: str
    kind: str
    fields: dict[str, Any]
    argv: list[str]
    started: str
    folder: Path
    confirm: str | None = None
    proc: subprocess.Popen[bytes] | None = None
    code: int | None = None
    ended: str | None = None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.code is None


class Runner:
    """Starts, watches and lists jobs. `notify(event)` is told when one changes."""

    def __init__(self, notify: Callable[[str], None], *, folder: Path | None = None) -> None:
        self.notify = notify
        self.folder = Path(folder or root())
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    @property
    def current(self) -> Job | None:
        return next((j for j in self.jobs.values() if j.running), None)

    def start(self, kind: str, fields: dict[str, Any], confirm: str | None = None) -> Job:
        spec = KINDS.get(kind)
        if spec is None:
            raise JobError(f"job is one of {', '.join(KINDS)}")
        clean = spec.clean(dict(fields))
        if spec.metered:
            self._confirmed(clean, confirm)
        with self.lock:
            running = self.current
            if running is not None:
                raise Busy(running.id)
            now = dt.datetime.now(dt.UTC)
            job_id = f"{now:%Y%m%dT%H%M%S}{now.microsecond // 1000:03d}-{kind}"
            folder = self.folder / job_id
            folder.mkdir(parents=True, exist_ok=False)
            job = Job(
                job_id,
                kind,
                clean,
                spec.argv(clean),
                now.isoformat(timespec="seconds"),
                folder,
                confirm,
            )
            (folder / "request.json").write_text(
                json.dumps(
                    {
                        "id": job.id,
                        "kind": kind,
                        "fields": clean,
                        "argv": job.argv[1:],
                        "started": job.started,
                        "confirm": confirm,
                    },
                    indent=2,
                )
            )
            output = open(folder / "output.log", "wb")  # noqa: SIM115 -- the child owns it
            env = {**os.environ, eventlog.ENV_SESSION: job.id, "PYTHONUNBUFFERED": "1"}
            job.proc = subprocess.Popen(
                job.argv, stdout=output, stderr=subprocess.STDOUT, env=env, stdin=subprocess.DEVNULL
            )
            output.close()
            self.jobs[job.id] = job
        threading.Thread(target=self._watch, args=(job,), name=f"job-{job.id}", daemon=True).start()
        self.notify("job")
        return job

    def _confirmed(self, fields: dict[str, Any], confirm: str | None) -> None:
        """A fill spends metered requests: it needs a plan of the same thing, just seen."""
        if not confirm:
            raise JobError("a fill needs the id of the plan it confirms")
        plan = self.load(confirm)
        if plan is None or plan["kind"] != "plan":
            raise JobError(f"{confirm} is not a plan job")
        if plan["state"] != "ok":
            raise JobError(f"plan {confirm} did not finish ok ({plan['state']})")
        if plan["fields"] != fields:
            raise JobError("the fill must ask for exactly what the plan showed")
        age = dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(plan["started"])
        if age > PLAN_FRESH:
            raise JobError(f"plan {confirm} is older than {PLAN_FRESH}; plan again")

    def _watch(self, job: Job) -> None:
        assert job.proc is not None
        log = job.folder / "output.log"
        size = -1
        while job.proc.poll() is None:
            now = log.stat().st_size if log.exists() else 0
            if now != size:
                size = now
                self.notify("job")
            time.sleep(POLL)
        job.code = job.proc.returncode
        job.ended = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        self.notify("job")

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None or not job.running or job.proc is None:
            return False
        job.proc.send_signal(signal.SIGINT)
        return True

    # -- reading ----------------------------------------------------------------

    def _outcomes(self) -> dict[str, dict[str, Any]]:
        """Each job's child `cli.end`, found through the `cli.start` that names it."""
        children: dict[str, str] = {}
        found: dict[str, dict[str, Any]] = {}
        for e in eventlog.read(dt.datetime.now(dt.UTC) - dt.timedelta(days=30)):
            data = e.get("data") or {}
            if e.get("kind") == "cli.start" and data.get("parent"):
                children[e["session"]] = data["parent"]
            elif e.get("kind") == "cli.end" and e.get("session") in children:
                found[children[e["session"]]] = {"code": data.get("code"), "ended": e["ts"]}
        return found

    def load(
        self, job_id: str, outcomes: dict[str, dict[str, Any]] | None = None
    ) -> dict[str, Any] | None:
        """One job's request and state, from memory if this process ran it, else from disk."""
        if not re.fullmatch(r"\d{8}T\d{9}-[a-z]+", job_id or ""):
            return None
        folder = self.folder / job_id
        try:
            request = json.loads((folder / "request.json").read_text())
        except (OSError, ValueError):
            return None
        job = self.jobs.get(job_id)
        if job is not None and job.running:
            state, code, ended = "running", None, None
        elif job is not None:
            code, ended = job.code, job.ended
            state = "ok" if code == 0 else "interrupted" if code in (-2, 130) else "failed"
        else:
            found = (self._outcomes() if outcomes is None else outcomes).get(job_id)
            if found is None:
                state, code, ended = (
                    "lost",
                    None,
                    None,
                )  # killed with the server, or still elsewhere
            else:
                code, ended = found["code"], found["ended"]
                state = "ok" if code == 0 else "interrupted" if code == 130 else "failed"
        return {
            **request,
            "state": state,
            "code": code,
            "ended": ended,
            "metered": KINDS[request["kind"]].metered if request["kind"] in KINDS else False,
        }

    def output(self, job_id: str, offset: int = 0) -> dict[str, Any] | None:
        info = self.load(job_id)
        if info is None:
            return None
        log = self.folder / job_id / "output.log"
        try:
            with open(log, "rb") as fh:
                fh.seek(max(0, offset))
                chunk = fh.read(OUTPUT_CHUNK)
        except OSError:
            chunk = b""
        return {
            **info,
            "offset": max(0, offset),
            "next": max(0, offset) + len(chunk),
            "output": chunk.decode(errors="replace"),
        }

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self.folder.is_dir():
            return []
        names = sorted((p.name for p in self.folder.iterdir() if p.is_dir()), reverse=True)
        outcomes = self._outcomes()
        return [j for j in (self.load(n, outcomes) for n in names[:limit]) if j is not None]

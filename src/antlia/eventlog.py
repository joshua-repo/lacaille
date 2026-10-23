"""The system's event log: what every command did, in one place (root rule 9).

    @eventlog.command("vela")
    def main(argv=None) -> int: ...

Library code never imports this. It logs through stdlib `logging`,

    log.info("connected", extra={"kind": "auth.connect", "data": {...}})

and the handler a console script installs here writes every record to
`$LACAILLE_LOG` (default `~/.lacaille/log`), one JSONL file per UTC date, in
the envelope puppis's journal uses (`ts`, `session`, `kind`, `v`). Third-party
loggers are heard from WARNING up, so ib_async's errors land beside ours.

It sits in antlia because every package imports antlia, not because it is
market data. Stdlib only, and nothing else from antlia: a split antlia carries
it unchanged.

**A line is one `write()` to a file opened `O_APPEND`**, so parallel vela
cells and a running recorder share a file with no lock. A failed write warns
once on stderr and the command carries on: a full disk must not fail a
backtest.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, ParamSpec, TypeVar, cast

VERSION = 1
ENV_DIR = "LACAILLE_LOG"
ENV_SESSION = "LACAILLE_SESSION"
DEFAULT_DIR = "~/.lacaille/log"
#: Loggers heard at INFO. Everything else is heard from WARNING.
PACKAGES = ("antlia", "vela", "pictor", "puppis")

P = ParamSpec("P")
R = TypeVar("R")

_session: str | None = None
_installed = False
_install_lock = threading.Lock()


def root() -> Path:
    """The log directory, resolved now: a test that sets `LACAILLE_LOG` is isolated."""
    return Path(os.environ.get(ENV_DIR) or DEFAULT_DIR).expanduser()


def session() -> str | None:
    """The current command's session id, or None outside a command."""
    return _session


def to_event(record: logging.LogRecord) -> dict[str, Any]:
    """One log record in the journal's envelope."""
    event: dict[str, Any] = {
        "ts": dt.datetime.fromtimestamp(record.created, dt.UTC).isoformat(timespec="milliseconds"),
        "session": _session,
        "kind": getattr(record, "kind", None) or "log",
        "v": VERSION,
        "level": record.levelname.lower(),
        "pkg": record.name.split(".")[0],
        "logger": record.name,
        "pid": record.process,
        "msg": record.getMessage(),
    }
    data = getattr(record, "data", None)
    if data:
        event["data"] = data
    if record.exc_info:
        event["exc"] = logging.Formatter().formatException(record.exc_info)
    return event


class JsonlHandler(logging.Handler):
    """Appends each record to the day's file, one line per `write()`."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.warned = False

    def emit(self, record: logging.LogRecord) -> None:
        path = root() / f"{dt.datetime.fromtimestamp(record.created, dt.UTC).date()}.jsonl"
        try:
            line = json.dumps(to_event(record), default=str, ensure_ascii=False) + "\n"
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except Exception as exc:
            if not self.warned:
                self.warned = True
                print(f"eventlog: cannot write {path}: {exc}", file=sys.stderr)


class StderrEcho(logging.Handler):
    """WARNING and up from other libraries, as `logging.lastResort` printed them.

    Installing any handler switches lastResort off, so without this ib_async's
    errors would vanish from the terminal. Our own packages are not echoed:
    what a command shows its user it prints itself, and its log calls are the
    record. `sys.stderr` is looked up per record, so a swapped stream (pytest's
    capture) is followed rather than written to after it closed.
    """

    def __init__(self) -> None:
        super().__init__(logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.split(".")[0] in PACKAGES:
            return
        try:
            sys.stderr.write(self.format(record) + "\n")
        except Exception:
            self.handleError(record)


def install() -> None:
    """Route every log record to the event log. Once per process; idempotent."""
    global _installed
    with _install_lock:
        if _installed:
            return
        top = logging.getLogger()
        top.addHandler(JsonlHandler())
        top.addHandler(StderrEcho())
        for name in PACKAGES:
            logging.getLogger(name).setLevel(logging.INFO)
        _installed = True


def command(pkg: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Wrap a console script's `main`: install the log, open a session, record its end.

    `cli.start` carries argv, cwd and the parent session (from
    `LACAILLE_SESSION`, which is set for child processes and restored after);
    `cli.end` carries `code`, `seconds` and `outcome` -- `ok`, `exit`,
    `interrupted`, or `crashed` with the traceback. A `SystemExit` is read for
    its code, not counted as a crash. The return value and any exception pass
    through untouched.
    """

    def wrap(main: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(main)
        def run(*args: P.args, **kwargs: P.kwargs) -> R:
            global _session
            install()
            log = logging.getLogger(f"{pkg}.cli")
            argv = _argv(args, kwargs)
            outer, parent = _session, os.environ.get(ENV_SESSION)
            _session = uuid.uuid4().hex[:12]
            os.environ[ENV_SESSION] = _session
            log.info(
                " ".join([pkg, *argv]),
                extra={
                    "kind": "cli.start",
                    "data": {"argv": argv, "cwd": os.getcwd(), "parent": parent},
                },
            )
            started = time.monotonic()
            code, outcome, failure = 0, "ok", None
            try:
                result = main(*args, **kwargs)
                code = result if isinstance(result, int) else 0
                return result
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
                raise
            except KeyboardInterrupt:
                code, outcome = 130, "interrupted"
                raise
            except BaseException as exc:
                code, outcome, failure = 1, "crashed", exc
                raise
            finally:
                if outcome == "ok" and code != 0:
                    outcome = "exit"
                level = {"ok": logging.INFO, "crashed": logging.ERROR}.get(outcome, logging.WARNING)
                log.log(
                    level,
                    f"{pkg} {outcome} ({code})",
                    exc_info=failure,
                    extra={
                        "kind": "cli.end",
                        "data": {
                            "code": code,
                            "outcome": outcome,
                            "seconds": round(time.monotonic() - started, 3),
                        },
                    },
                )
                _session = outer
                if parent is None:
                    os.environ.pop(ENV_SESSION, None)
                else:
                    os.environ[ENV_SESSION] = parent

        return run

    return wrap


def _argv(args: tuple[Any, ...], kwargs: dict[str, Any]) -> list[str]:
    # Every main here takes `argv` first and means sys.argv[1:] by None.
    given = kwargs.get("argv", args[0] if args else None)
    return [str(a) for a in (sys.argv[1:] if given is None else cast(Iterable[Any], given))]


def read(
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
    *,
    base: Path | None = None,
) -> Iterator[dict[str, Any]]:
    """Every event in `[since, until)`, in file order (oldest first).

    A line that does not parse -- the torn last line of a killed writer -- is
    skipped, not fatal: the reader is how a crash gets looked at.
    """
    folder = base or root()
    if not folder.is_dir():
        return
    first = since.astimezone(dt.UTC).date() if since else None
    last = until.astimezone(dt.UTC).date() if until else None
    for path in sorted(folder.glob("*.jsonl")):
        try:
            day = dt.date.fromisoformat(path.stem)
        except ValueError:
            continue
        if (first and day < first) or (last and day > last):
            continue
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    event = json.loads(line)
                    ts = dt.datetime.fromisoformat(event["ts"])
                except (ValueError, KeyError, TypeError):
                    continue
                if (since and ts < since) or (until and ts >= until):
                    continue
                yield event

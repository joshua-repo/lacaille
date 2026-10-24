"""One session per account, across processes (`SourceSpec.one_session`).

ThetaData invalidates a session the moment a second one opens -- "Invalid
session ID. This can occur if more than one terminal is running" -- and it
killed a fill a hundred requests deep that way. A lock inside one process
cannot see a second process, so this is an exclusive `flock` on
`<ANTLIA_HOME>/locks/<source>.lock`, taken before `connect()` and held for
the pooled session's life. The holder writes its pid and command line into
the file, so the refusal can name it.

The kernel drops a flock when its process dies: a killed fill leaves no
stale lock to clean up. Stdlib only; on a platform without `fcntl` there is
no lock and the old behaviour returns.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from antlia.auth.credentials import home
from antlia.auth.errors import SessionBusy

try:
    import fcntl
except ImportError:  # pragma: no cover -- not POSIX
    fcntl = None  # type: ignore[assignment]


@dataclass(frozen=True, slots=True)
class Held:
    fd: int
    path: Path


def path_for(source: str) -> Path:
    return home() / "locks" / f"{source}.lock"


def _describe(pid: int) -> str:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode().strip()
    except OSError:
        cmd = ""
    return f"pid {pid}" + (f": {cmd}" if cmd else "")


def acquire(source: str) -> Held | None:
    """Take the source's lock, or raise `SessionBusy` naming who holds it."""
    if fcntl is None:  # pragma: no cover
        return None
    path = path_for(source)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        text = os.pread(fd, 64, 0).decode(errors="replace").strip()
        os.close(fd)
        holder = _describe(int(text)) if text.isdigit() else text
        raise SessionBusy(source, holder) from None
    os.ftruncate(fd, 0)
    os.pwrite(fd, str(os.getpid()).encode(), 0)
    return Held(fd, path)


def release(held: Held | None) -> None:
    if held is None or fcntl is None:
        return
    try:
        fcntl.flock(held.fd, fcntl.LOCK_UN)
    finally:
        os.close(held.fd)

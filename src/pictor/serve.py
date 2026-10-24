"""`pictor serve`: the page, live, on 127.0.0.1.

Phase 1 of the root file's "Orchestration": read-only. The page is the same
single-file bundle `pictor calendar` writes, with the current payload baked
in and `served: true`, so it then subscribes to `/api/events` and refetches
`/api/state` whenever something it shows has changed.

**A route whitelist, never a directory mount.** Four routes and a 404:

    GET /             the page
    GET /api/state    the payload as JSON
    GET /api/run?name=<id>   one run's summary and trading-P&L curve
    GET /api/rows?table=eq|option&...   a search of the store (never a fetch)
    GET /api/events   server-sent events: `state` (refetch) or `reload`
    POST /api/integrity   run antlia's integrity check again (it only reads)
    POST /api/jobs        start a job: {kind, fields, confirm?} (`pictor.jobs`)
    POST /api/jobs/cancel?id=   interrupt a running job
    GET /api/jobs         recent jobs, newest first
    GET /api/job?id=&from=      one job's state and output from a byte offset

A run id is matched against the runs root's own listing, never joined into
a path (`payload.run_detail`).

**Live by polling.** A watcher thread fingerprints, once a second, what the
payload is built from -- the runs folder, the event log, the store's ledger
and recording log -- and the built page. A data change rebuilds the payload
once and sends `state`; a new build sends `reload`. Stdlib only: one user,
a handful of routes, and an event stream is just a long response.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from antlia import eventlog
from pictor import browse, jobs, payload
from pictor.charts.calendar import TEMPLATE_PATH, render
from pictor.publish.runs import default_root

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
DEFAULT_PORT = 8740
#: Seconds between fingerprints, and between keep-alive comments on a quiet stream.
POLL = 1.0
KEEPALIVE = 15.0


def _tree(root: Path, pattern: str) -> tuple[Any, ...]:
    """Every matching file under `root`, with size and mtime. Empty when absent."""
    if not root.is_dir():
        return ()
    found = []
    for path in root.rglob(pattern):
        try:
            st = path.stat()
        except OSError:  # removed between listing and stat
            continue
        found.append((str(path), st.st_size, st.st_mtime_ns))
    return tuple(sorted(found))


class Hub:
    """The current payload, the last integrity check, and every open event stream."""

    def __init__(self, build: Callable[[], dict], check: Callable[[], dict] | None = None) -> None:
        self.build = build
        self.check = check
        self.data = build()
        self.integrity: dict = dict(payload.NOT_CHECKED)
        self.lock = threading.Lock()
        self.streams: list[queue.Queue[str]] = []

    @property
    def payload(self) -> dict:
        return {**self.data, "integrity": self.integrity}

    def refresh(self) -> None:
        self.data = self.build()
        self.send("state")

    def start_check(self) -> bool:
        """Run the integrity check in the background, unless one is running.

        It takes most of a minute on a real store, which is why it runs on
        start and on request and never per refresh.
        """
        if self.check is None:
            return False
        with self.lock:
            if self.integrity.get("state") == "running":
                return False
            self.integrity = {"state": "running", "last": self.integrity}

        def run() -> None:
            assert self.check is not None
            self.integrity = self.check()
            self.send("state")

        threading.Thread(target=run, name="pictor-integrity", daemon=True).start()
        self.send("state")
        return True

    def send(self, event: str) -> None:
        with self.lock:
            for stream in self.streams:
                stream.put(event)

    def subscribe(self) -> queue.Queue[str]:
        stream: queue.Queue[str] = queue.Queue()
        with self.lock:
            self.streams.append(stream)
        return stream

    def unsubscribe(self, stream: queue.Queue[str]) -> None:
        with self.lock:
            if stream in self.streams:
                self.streams.remove(stream)


class Watcher(threading.Thread):
    """Fingerprints the payload's sources and the built page, once a second."""

    def __init__(self, hub: Hub, *, runs_root: Path, store_dirs: tuple[Path, ...]) -> None:
        super().__init__(name="pictor-watch", daemon=True)
        self.hub = hub
        self.runs_root = runs_root
        self.store_dirs = store_dirs
        self.stop = threading.Event()

    def data(self) -> tuple[Any, ...]:
        return (
            _tree(self.runs_root, "summary.json"),
            _tree(eventlog.root(), "*.jsonl"),
            *(_tree(d, "*.parquet") for d in self.store_dirs),
        )

    def page(self) -> int:
        try:
            return TEMPLATE_PATH.stat().st_mtime_ns
        except OSError:
            return 0

    def run(self) -> None:
        data, page = self.data(), self.page()
        while not self.stop.wait(POLL):
            try:
                now_data, now_page = self.data(), self.page()
                if now_data != data:
                    data = now_data
                    self.hub.refresh()
                if now_page != page:
                    page = now_page
                    self.hub.send("reload")
            except Exception:  # a bad poll must not end the watching
                log.exception("pictor serve: watch failed", extra={"kind": "pictor.watch_failed"})


def _number(text: str | None) -> float | None:
    return None if text is None else float(text)


def handler_for(
    hub: Hub, runs_root: Path, runner: jobs.Runner | None = None
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "pictor"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 -- stdlib's name
            pass  # one line per request is noise; failures are logged where they happen

        def send_body(self, body: bytes, kind: str, status: int = HTTPStatus.OK) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data, default=str).encode()
            self.send_body(body, "application/json", status)

        def do_GET(self) -> None:  # noqa: N802 -- stdlib's name
            url = urlsplit(self.path)
            if url.path == "/":
                self.send_body(render(hub.payload).encode(), "text/html; charset=utf-8")
            elif url.path == "/api/state":
                self.send_json(hub.payload)
            elif url.path == "/api/run":
                name = (parse_qs(url.query).get("name") or [""])[0]
                detail = payload.run_detail(name, runs_root)
                if detail is None:
                    self.send_json({"error": f"no run {name!r}"}, HTTPStatus.NOT_FOUND)
                else:
                    self.send_json(detail)
            elif url.path == "/api/jobs" and runner is not None:
                self.send_json(runner.recent())
            elif url.path == "/api/job" and runner is not None:
                q = parse_qs(url.query)
                try:
                    offset = int((q.get("from") or ["0"])[0])
                except ValueError:
                    offset = 0
                found = runner.output((q.get("id") or [""])[0], offset)
                if found is None:
                    self.send_json({"error": "no such job"}, HTTPStatus.NOT_FOUND)
                else:
                    self.send_json(found)
            elif url.path == "/api/rows":
                self.rows(parse_qs(url.query))
            elif url.path == "/api/events":
                self.stream()
            else:
                self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802 -- stdlib's name
            url = urlsplit(self.path)
            if url.path == "/api/integrity":
                started = hub.start_check()
                self.send_json({"started": started}, HTTPStatus.ACCEPTED)
            elif url.path == "/api/jobs" and runner is not None:
                self.start_job()
            elif url.path == "/api/jobs/cancel" and runner is not None:
                job_id = (parse_qs(url.query).get("id") or [""])[0]
                self.send_json({"cancelled": runner.cancel(job_id)}, HTTPStatus.ACCEPTED)
            else:
                self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def start_job(self) -> None:
            assert runner is not None
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 10_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict) or not isinstance(body.get("fields", {}), dict):
                    raise jobs.JobError("send {kind, fields, confirm?}")
                job = runner.start(
                    str(body.get("kind")), body.get("fields") or {}, body.get("confirm")
                )
            except (jobs.JobError, ValueError) as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except jobs.Busy as exc:
                self.send_json({"error": str(exc), "running": exc.running}, HTTPStatus.CONFLICT)
                return
            self.send_json({"id": job.id}, HTTPStatus.ACCEPTED)

        def rows(self, query: dict[str, list[str]]) -> None:
            arg = {k: v[0] for k, v in query.items() if v and v[0] != ""}
            table = arg.pop("table", "")
            try:
                if table == "eq":
                    answer = browse.eq_rows(arg.get("symbol"), arg.get("start"), arg.get("end"))
                elif table == "option":
                    answer = browse.option_rows(
                        arg.get("symbol"),
                        arg.get("date"),
                        arg.get("expiration"),
                        _number(arg.get("strike_lo")),
                        _number(arg.get("strike_hi")),
                        arg.get("right"),
                    )
                else:
                    self.send_json({"error": "table is eq or option"}, HTTPStatus.NOT_FOUND)
                    return
            except ValueError as exc:  # a bad date or right: the reader's to fix
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.send_json(answer)

        def stream(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            events = hub.subscribe()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        event = events.get(timeout=KEEPALIVE)
                        self.wfile.write(f"event: {event}\ndata: {{}}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the tab closed
            finally:
                hub.unsubscribe(events)

    return Handler


def serve(
    *,
    port: int = DEFAULT_PORT,
    watchlist: dict | None = None,
    runs_root: Path | None = None,
    on_ready: Callable[[str], None] | None = None,
) -> None:
    """Serve until interrupted. `on_ready` gets the URL once the socket listens."""
    from antlia import history
    from antlia.history.store import ledger_dir, recordings_dir

    root = Path(runs_root or default_root()).expanduser()
    store = Path(history.path())
    hub = Hub(
        lambda: payload.build(served=True, watchlist=watchlist, runs_root=root),
        check=payload.integrity,
    )
    runner = jobs.Runner(hub.send)
    server = ThreadingHTTPServer((HOST, port), handler_for(hub, root, runner))
    server.daemon_threads = True
    watcher = Watcher(hub, runs_root=root, store_dirs=(ledger_dir(store), recordings_dir(store)))
    watcher.start()
    hub.start_check()
    url = f"http://{HOST}:{server.server_address[1]}/"
    log.info(f"serving {url}", extra={"kind": "pictor.serve", "data": {"url": url}})
    if on_ready is not None:
        on_ready(url)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        watcher.stop.set()
        server.server_close()

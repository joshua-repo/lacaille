from __future__ import annotations

import datetime as dt
import functools
import json
import platform
import subprocess
import webbrowser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from typing import Annotated

import typer

from antlia import eventlog
from pictor import status as monitor
from pictor.charts import build_calendar_html
from pictor.watchlist import load_watchlist

app = typer.Typer(
    help="Pictor: the rendering layer -- a market/research dashboard and weekly posts."
)


@app.callback()
def _main() -> None:
    pass


@app.command()
def calendar(
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Path to write the HTML page to.")
    ] = Path("bull_spread_calendar.html"),
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the page in a browser after writing it.")
    ] = False,
    watchlist: Annotated[
        Path | None,
        typer.Option(
            "--watchlist",
            help="Watchlist TOML for Analysis > Portfolio (default: $PICTOR_WATCHLIST, else ~/.pictor/watchlist.toml).",
        ),
    ] = None,
) -> None:
    """Render the dashboard: the Analysis and Research workspaces in one page."""
    try:
        watch = load_watchlist(watchlist)
    except ValueError as exc:
        # A watchlist with a typo in it is fatal, unlike a missing one: an
        # empty Portfolio would look exactly like having no list at all.
        typer.echo(f"error: watchlist unreadable -- {exc}", err=True)
        raise typer.Exit(1) from None
    if not watch.found:
        typer.echo(f"note: no watchlist at {watch.path} -- Portfolio will be empty", err=True)

    output.write_text(build_calendar_html(watchlist=watch))
    typer.echo(f"Wrote {output} ({len(watch.symbols)} watched)")

    if open_browser:
        _serve_and_open(output)


@app.command()
def post(
    question: Annotated[
        Path, typer.Argument(help="The registered question.toml, committed in its posts repo.")
    ],
    runs: Annotated[
        Path | None, typer.Option(help="vela runs root (default: $VELA_RUNS, else ~/.vela/runs).")
    ] = None,
    brand: Annotated[
        Path | None,
        typer.Option(help="Brand directory holding brand.toml (default: $BAYSWATER_BRAND)."),
    ] = None,
) -> None:
    """Build one weekly post -- post.png, post.md, lock.json -- or refuse, saying which house rule failed."""
    # Imported here: the publish path needs the `publish` extra (matplotlib),
    # and nothing else in the CLI should pay for it or fail without it.
    import importlib.util

    if importlib.util.find_spec("matplotlib") is None:
        # Checked up front: matplotlib is imported deep inside the chart step,
        # where a missing extra would surface as a traceback after the house
        # rules had already passed.
        typer.echo(
            "error: `pictor post` needs the publish extra -- uv sync --extra publish", err=True
        )
        raise typer.Exit(1)
    from pictor.publish import Refused, build_post
    from pictor.publish.brand import BrandError
    from pictor.publish.question import QuestionError
    from pictor.publish.render import RenderError
    from pictor.publish.runs import RunError, default_root

    try:
        built = build_post(question, runs or default_root(), brand)
    except Refused as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(1) from None
    except (QuestionError, BrandError, RunError, RenderError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from None

    o, sel = built.outcome, built.selection
    typer.echo(f"verdict: {o.verdict} -- {o.reason}")
    typer.echo(f"title:   {o.title}")
    typer.echo(
        f"runs:    {sel.treatment.run.name} (1 of {sel.treatment.matched}), "
        f"{sel.baseline.run.name} (1 of {sel.baseline.matched})"
    )
    typer.echo(f"text:    {built.words} words")
    typer.echo(f"wrote:   {built.out}/post.png, post.md, lock.json")


@app.command()
def serve(
    port: Annotated[int, typer.Option(help="Port on 127.0.0.1 (0 picks a free one).")] = 8740,
    open_browser: Annotated[bool, typer.Option("--open", help="Open the page in a browser.")] = False,
    watchlist: Annotated[Path | None, typer.Option("--watchlist", help="Watchlist TOML for Analysis > Portfolio (default: $PICTOR_WATCHLIST, else ~/.pictor/watchlist.toml).")] = None,
) -> None:
    """Serve the dashboard live: it updates itself when a run, a fill or a recording lands. Ctrl+C stops it."""
    from pictor.charts.calendar import watchlist_data
    from pictor.serve import serve as run_server

    try:
        watch = load_watchlist(watchlist)
    except ValueError as exc:
        typer.echo(f"error: watchlist unreadable -- {exc}", err=True)
        raise typer.Exit(1) from None

    def ready(url: str) -> None:
        typer.echo(f"pictor serving {url}  (Ctrl+C stops it)")
        if open_browser:
            _open_url(url)

    try:
        run_server(port=port, watchlist=watchlist_data(watch), on_ready=ready)
    except OSError as exc:
        typer.echo(f"error: cannot listen on 127.0.0.1:{port} -- {exc}", err=True)
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        typer.echo("stopped")


@app.command()
def status(
    since: Annotated[str, typer.Option(help="How far back: 90m, 24h, 7d.")] = "24h",
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the same as one JSON object.")
    ] = False,
) -> None:
    """Everything the system recorded, in one place: commands, connections, problems, recordings, runs."""
    try:
        window = monitor.parse_since(since)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from None
    found = monitor.gather(window)
    if as_json:
        typer.echo(json.dumps(found, indent=2, default=str))
        return
    for line in _status_lines(found, since):
        typer.echo(line)


def _when(stamp: object) -> str:
    """`10-23 09:30:01Z`, from an ISO string or a datetime."""
    at = stamp if isinstance(stamp, dt.datetime) else dt.datetime.fromisoformat(str(stamp))
    return at.astimezone(dt.UTC).strftime("%m-%d %H:%M:%SZ")


def _status_lines(found: dict, since: str, shown: int = 20) -> list[str]:
    lines = [f"event log  {found['log']}   since {_when(found['since'])} ({since})", ""]

    cmds = found["commands"]
    lines.append(f"commands  {len(cmds)}")
    for c in cmds[:shown]:
        if c["outcome"] == "running":
            how = f"running  pid {c['pid']}"
        elif c["outcome"] == "vanished":
            how = f"VANISHED pid {c['pid']} (no end recorded)"
        else:
            how = f"{c['outcome']:<8} {c['code']}  {c['seconds']:.1f}s"
        argv = " ".join([c["pkg"] or "?", *c["argv"]])
        lines.append(f"  {_when(c['ts'])}  {argv[:60]:<60}  {how}")
    if len(cmds) > shown:
        lines.append(f"  ... {len(cmds) - shown} older")

    lines += ["", "connections"]
    for c in found["connections"] or [{"none": True}]:
        if c.get("none"):
            lines.append("  none recorded")
            break
        lines.append(
            f"  {c['source']} {c['profile'] or '-':<7} {c['kind']:<22} {_when(c['ts'])}  {c['msg']}"
        )

    probs = found["problems"]
    lines += ["", f"problems  {sum(p['count'] for p in probs)} in {len(probs)} kinds"]
    for p in probs[:shown]:
        lines.append(
            f"  {p['level'].upper():<8} x{p['count']:<4} last {_when(p['last'])}  {p['logger']}: {p['msg']}"
        )

    rec = found["recordings"]
    lines += ["", "recordings"]
    if rec.get("error"):
        lines.append(f"  unavailable: {rec['error']}")
    for r in rec["latest"]:
        last = r["last"]
        tally = ", ".join(f"{n} {s}" for s, n in sorted(r["tally"].items())) or "none in window"
        lines.append(
            f"  {r['symbol']} {r['table']}  last {_when(last['scheduled_at'])} {last['status']}"
            f" {last['rows'] or 0} rows   window: {tally}"
        )
    if not rec["latest"] and not rec.get("error"):
        lines.append("  none recorded")

    rs = found["runs"]
    lines += ["", f"runs  {rs.get('count', 0)} in the runs folder"]
    if rs.get("error"):
        lines.append(f"  unreadable: {rs['error']}")
    for r in rs["latest"]:
        lines.append(f"  {_when(r['run_at'])}  {r['path']}")
    return lines


def _is_wsl() -> bool:
    return "microsoft" in platform.uname().release.lower()


def _open_url(url: str) -> None:
    if _is_wsl():
        # webbrowser/gio have no browser registered inside WSL itself; hop
        # out to the Windows side, which owns the actual default browser.
        # WSL2 forwards 127.0.0.1 to the host, so the URL is reachable.
        subprocess.Popen(
            ["explorer.exe", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    else:
        webbrowser.open(url)


def _serve_and_open(output: Path) -> None:
    """Serve `output` over localhost and open it in a browser.

    Always uses an http://127.0.0.1 URL rather than file:// -- under plain
    local use that opens directly; under WSL the local filesystem path isn't
    what Windows' browser expects either, and 127.0.0.1 is forwarded to the
    host; under Remote-SSH the local browser can't reach the remote
    filesystem at all, so file:// fails there too
    (`gio: ... Failed to find default application`). Serves exactly one
    request then exits; not a persistent daemon.
    """
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(output.parent))
    server = HTTPServer(("127.0.0.1", 0), handler)
    server.timeout = 20  # give port forwarding (Remote-SSH / WSL) a moment to kick in
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/{output.name}"

    typer.echo(f"Serving at {url}")
    typer.echo("(if nothing opens within ~20s, open that URL manually.)")
    _open_url(url)
    server.handle_request()
    server.server_close()


@eventlog.command("pictor")
def main() -> None:
    """The console script: typer's app, with the event log around it."""
    app()


if __name__ == "__main__":
    main()

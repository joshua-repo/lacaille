"""The event log: one record per command, every library's warnings, one file a day."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
import subprocess
import sys

import pytest

from antlia import eventlog


def events(path):
    return [json.loads(line) for f in sorted(path.glob("*.jsonl")) for line in f.open()]


def kinds(path):
    return [e["kind"] for e in events(path)]


def test_a_command_records_its_start_and_end(isolated_event_log):
    @eventlog.command("vela")
    def main(argv=None):
        return 0

    assert main(["AAPL", "--start", "2026-01-05"]) == 0
    start, end = events(isolated_event_log)
    assert start["kind"] == "cli.start" and end["kind"] == "cli.end"
    assert start["data"]["argv"] == ["AAPL", "--start", "2026-01-05"]
    assert start["session"] == end["session"] and len(start["session"]) == 12
    assert end["data"]["outcome"] == "ok" and end["data"]["code"] == 0
    assert {start["v"], start["pkg"], start["pid"]} == {1, "vela", os.getpid()}
    # The session is the command's, not the process's.
    assert eventlog.session() is None and "LACAILLE_SESSION" not in os.environ


@pytest.mark.parametrize(
    ("ending", "code", "outcome", "level"),
    [
        (3, 3, "exit", "warning"),
        (SystemExit(4), 4, "exit", "warning"),
        (SystemExit(None), 0, "ok", "info"),
        (KeyboardInterrupt(), 130, "interrupted", "warning"),
    ],
)
def test_how_a_command_ended(isolated_event_log, ending, code, outcome, level):
    @eventlog.command("vela")
    def main(argv=None):
        if isinstance(ending, BaseException):
            raise ending
        return ending

    with contextlib.suppress(SystemExit, KeyboardInterrupt):
        main([])
    end = events(isolated_event_log)[-1]
    assert (end["data"]["code"], end["data"]["outcome"], end["level"]) == (code, outcome, level)


def test_a_crash_is_recorded_with_its_traceback_and_still_raises(isolated_event_log):
    @eventlog.command("antlia")
    def main(argv=None):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        main([])
    end = events(isolated_event_log)[-1]
    assert end["data"]["outcome"] == "crashed" and end["level"] == "error"
    assert "RuntimeError: boom" in end["exc"]


def test_a_child_command_names_its_parent(isolated_event_log):
    @eventlog.command("vela")
    def child(argv=None):
        return 0

    @eventlog.command("pictor")
    def parent(argv=None):
        return child([])

    parent([])
    starts = [e for e in events(isolated_event_log) if e["kind"] == "cli.start"]
    assert starts[1]["data"]["parent"] == starts[0]["session"]


def test_library_records_carry_the_session_kind_and_data(isolated_event_log):
    @eventlog.command("antlia")
    def main(argv=None):
        logging.getLogger("antlia.auth.pool").info(
            "ibkr connected", extra={"kind": "auth.connect", "data": {"source": "ibkr"}}
        )
        return 0

    main([])
    start, connect, _ = events(isolated_event_log)
    assert connect["kind"] == "auth.connect" and connect["data"] == {"source": "ibkr"}
    assert connect["session"] == start["session"] and connect["logger"] == "antlia.auth.pool"


def test_other_libraries_are_heard_from_warning_and_echoed(isolated_event_log, capsys):
    @eventlog.command("antlia")
    def main(argv=None):
        logging.getLogger("ib_async.client").info("Connecting to 127.0.0.1:4002")
        logging.getLogger("ib_async.wrapper").error("Error 10091, reqId 7: subscription")
        logging.getLogger("antlia.live").warning("ours, not echoed")
        return 0

    main([])
    logged = [e["msg"] for e in events(isolated_event_log) if e["kind"] == "log"]
    assert logged == ["Error 10091, reqId 7: subscription", "ours, not echoed"]
    # What lastResort used to print, still printed; our own records are not.
    assert capsys.readouterr().err == "Error 10091, reqId 7: subscription\n"


def test_an_unwritable_log_warns_once_and_the_command_goes_on(monkeypatch, tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv("LACAILLE_LOG", str(blocker / "log"))

    @eventlog.command("vela")
    def main(argv=None):
        return 0

    handler = next(h for h in logging.getLogger().handlers if isinstance(h, eventlog.JsonlHandler))
    monkeypatch.setattr(handler, "warned", False)
    assert main([]) == 0
    assert capsys.readouterr().err.count("eventlog: cannot write") == 1


def test_read_filters_the_window_and_skips_a_torn_line(tmp_path):
    day = tmp_path / "2026-10-23.jsonl"
    lines = [
        {"ts": "2026-10-23T09:00:00.000+00:00", "kind": "a"},
        {"ts": "2026-10-23T11:00:00.000+00:00", "kind": "b"},
    ]
    day.write_text("".join(json.dumps(e) + "\n" for e in lines) + '{"ts": "2026-10-23T12')
    (tmp_path / "2026-10-20.jsonl").write_text(json.dumps({"ts": "2026-10-20T09:00:00+00:00"}))
    (tmp_path / "notes.jsonl").write_text("not a day")

    since = dt.datetime(2026, 10, 23, 10, tzinfo=dt.UTC)
    assert [e["kind"] for e in eventlog.read(since, base=tmp_path)] == ["b"]
    assert len(list(eventlog.read(base=tmp_path))) == 3
    assert list(eventlog.read(base=tmp_path / "missing")) == []


def test_the_library_never_imports_the_event_log():
    # Library code logs through stdlib logging; only the console scripts
    # import this module.
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import antlia.auth, antlia.history, sys; print('antlia.eventlog' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.strip() == "False"

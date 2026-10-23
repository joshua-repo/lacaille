"""`pictor status`: every home a record has, read in one place, opening nothing."""

from __future__ import annotations

import datetime as dt
import json
import os

import pytest

from pictor import status

NOW = dt.datetime(2026, 10, 23, 12, tzinfo=dt.UTC)
DEAD_PID = 2**22 + 1  # above Linux's pid_max default: never a live process


def ts(hours_ago: float) -> str:
    return (NOW - dt.timedelta(hours=hours_ago)).isoformat(timespec="milliseconds")


def write(log_dir, *events):
    with open(log_dir / f"{NOW.date()}.jsonl", "a") as fh:
        for e in events:
            fh.write(json.dumps({"v": 1, "level": "info", "pkg": "antlia", **e}) + "\n")


def start(session, hours_ago, pid, argv=("history", "fill")):
    return {
        "kind": "cli.start",
        "session": session,
        "ts": ts(hours_ago),
        "pid": pid,
        "data": {"argv": list(argv)},
    }


def end(session, hours_ago, code=0, outcome="ok"):
    return {
        "kind": "cli.end",
        "session": session,
        "ts": ts(hours_ago),
        "data": {"code": code, "outcome": outcome, "seconds": 1.5},
    }


@pytest.fixture
def found(tmp_path, isolated_event_log):
    def gather(since=dt.timedelta(hours=24)):
        return status.gather(since, now=NOW, runs_root=tmp_path / "runs", store=tmp_path / "store")

    return gather


def test_commands_end_run_or_vanish(found, isolated_event_log):
    write(
        isolated_event_log,
        start("a", 5, DEAD_PID),
        end("a", 4.9),
        start("b", 3, DEAD_PID),
        end("b", 2.9, code=3, outcome="exit"),
        start("c", 2, os.getpid(), ("history", "record", "SPY")),  # still running
        start("d", 1, DEAD_PID),  # killed: no end
    )
    rows = {c["session"]: c for c in found()["commands"]}
    assert rows["a"]["outcome"] == "ok" and rows["b"]["code"] == 3
    assert rows["c"]["outcome"] == "running" and rows["d"]["outcome"] == "vanished"
    assert [c["session"] for c in found()["commands"]] == ["d", "c", "b", "a"]  # newest first


def test_a_long_running_command_is_kept_past_the_window(found, isolated_event_log):
    write(isolated_event_log, start("old", 30, os.getpid()), start("gone", 30, DEAD_PID))
    assert [c["session"] for c in found()["commands"]] == ["old"]


def test_problems_are_grouped_and_connections_keep_the_latest(found, isolated_event_log):
    # IBKR's 10091 names the contract at the end: one problem, not one per contract.
    head = "Error 10091: Part of requested market data requires additional subscription. " * 2
    flood = [
        {
            "kind": "log",
            "ts": ts(1 - i / 100),
            "level": "error",
            "logger": "ib_async.wrapper",
            "msg": f"{head}SPY {745 + i}P",
        }
        for i in range(3)
    ]
    write(
        isolated_event_log,
        {
            "kind": "auth.connect_failed",
            "ts": ts(2),
            "level": "warning",
            "logger": "antlia.auth.pool",
            "msg": "ibkr: refused",
            "data": {"source": "ibkr", "profile": "paper"},
        },
        {
            "kind": "auth.connect",
            "ts": ts(1.5),
            "logger": "antlia.auth.pool",
            "msg": "ibkr connected",
            "data": {"source": "ibkr", "profile": "paper"},
        },
        *flood,
        end("z", 0.5, code=1, outcome="crashed") | {"level": "error", "logger": "vela.cli"},
    )
    out = found()
    assert [(c["source"], c["kind"]) for c in out["connections"]] == [("ibkr", "auth.connect")]
    # A command's own end is `commands`' to show, not a problem.
    assert [(p["logger"], p["count"]) for p in out["problems"]] == [
        ("ib_async.wrapper", 3),
        ("antlia.auth.pool", 1),
    ]


def test_nothing_recorded_is_an_answer_not_an_error(found):
    out = found()
    assert out["commands"] == [] and out["problems"] == [] and out["connections"] == []
    assert out["recordings"] == {"latest": []}
    assert out["runs"] == {"count": 0, "skipped": 0, "latest": []}


@pytest.mark.parametrize(
    ("text", "hours"), [("24h", 24), ("90m", 1.5), ("7d", 168), ("30s", 30 / 3600)]
)
def test_since(text, hours):
    assert status.parse_since(text) == dt.timedelta(hours=hours)


@pytest.mark.parametrize("text", ["", "24", "h", "1w"])
def test_since_refuses_what_it_cannot_read(text):
    with pytest.raises(ValueError, match="--since"):
        status.parse_since(text)

"""Jobs from the page: fixed commands, validated fields, a fill only behind a plan."""

from __future__ import annotations

import datetime as dt
import json
import sys
import time

import pytest

from pictor import jobs

PLAN = {
    "table": "option_eod",
    "symbol": "aapl",
    "start": "2026-07-01",
    "end": "2026-07-17",
    "max_dte": 45,
}


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setenv("LACAILLE_JOBS", str(tmp_path / "jobs"))
    events: list[str] = []
    r = jobs.Runner(events.append)
    r.events = events  # type: ignore[attr-defined]
    return r


def fake_kind(monkeypatch, name, code):
    """A job kind whose child is a tiny Python program instead of antlia or vela."""
    spec = jobs.KINDS[name]
    monkeypatch.setitem(
        jobs.KINDS,
        name,
        jobs.Kind(
            spec.name, spec.title, spec.metered, spec.clean, lambda f: [sys.executable, "-c", code]
        ),
    )


def finish(runner, job, timeout=10.0):
    deadline = time.monotonic() + timeout
    while runner.load(job.id)["state"] == "running":
        assert time.monotonic() < deadline, "job did not finish"
        time.sleep(0.05)
    return runner.output(job.id)


# -- fields and argv ------------------------------------------------------------


def test_a_plan_is_built_from_fields_never_from_a_command_line():
    clean = jobs.KINDS["plan"].clean(PLAN)
    argv = jobs.KINDS["plan"].argv(clean)
    assert argv[1:] == [
        "-m",
        "antlia.cli",
        "history",
        "plan",
        "option_eod",
        "AAPL",
        "--start",
        "2026-07-01",
        "--end",
        "2026-07-17",
        "--max-dte",
        "45",
    ]


def test_a_backtest_never_fetches():
    clean = jobs.KINDS["backtest"].clean(
        {
            "symbol": "AAPL",
            "start": "2025-09-01",
            "end": "2026-07-18",
            "iv_rank": "0.5",
            "envelope": True,
            "fetch": True,
        }
    )
    argv = jobs.KINDS["backtest"].argv(clean)
    assert (
        "--fetch" not in argv
        and "--envelope" in argv
        and argv[argv.index("--iv-rank") + 1] == "0.5"
    )


@pytest.mark.parametrize(
    "fields",
    [
        {**PLAN, "symbol": "AAPL; rm -rf ~"},
        {**PLAN, "table": "option_eod --refresh"},
        {**PLAN, "start": "2026-07-18"},  # after end
        {**PLAN, "end": "yesterday"},
        {**PLAN, "table": "equity_eod"},  # max_dte is for options
        {**PLAN, "max_dte": "-1"},
    ],
)
def test_a_bad_field_is_refused(fields):
    with pytest.raises(jobs.JobError):
        jobs.KINDS["plan"].clean(fields)


def test_a_bad_label_is_refused():
    with pytest.raises(jobs.JobError, match="label"):
        jobs.KINDS["backtest"].clean(
            {"symbol": "AAPL", "start": "2025-09-01", "end": "2025-12-01", "label": "../../x"}
        )


def test_an_unknown_kind_is_refused(runner):
    with pytest.raises(jobs.JobError, match="job is one of"):
        runner.start("shell", {})


# -- running --------------------------------------------------------------------


def test_a_job_runs_writes_its_output_and_says_how_it_ended(runner, monkeypatch):
    fake_kind(monkeypatch, "plan", "print('0 requests (already covered)')")
    job = runner.start("plan", PLAN)
    out = finish(runner, job)
    assert (out["state"], out["code"]) == ("ok", 0)
    assert "already covered" in out["output"]
    request = json.loads((job.folder / "request.json").read_text())
    assert request["fields"]["symbol"] == "AAPL" and "job" in runner.events


def test_one_job_at_a_time(runner, monkeypatch):
    fake_kind(monkeypatch, "plan", "import time; time.sleep(30)")
    job = runner.start("plan", PLAN)
    try:
        with pytest.raises(jobs.Busy) as caught:
            runner.start("plan", PLAN)
        assert caught.value.running == job.id
    finally:
        runner.cancel(job.id)
    assert finish(runner, job)["state"] == "interrupted"


def test_output_is_read_from_an_offset(runner, monkeypatch):
    fake_kind(monkeypatch, "plan", "print('one'); print('two')")
    job = runner.start("plan", PLAN)
    first = finish(runner, job)
    rest = runner.output(job.id, len("one\n"))
    assert first["next"] == len(first["output"].encode()) and rest["output"] == "two\n"


def test_a_job_s_child_names_it_and_its_outcome_survives_a_restart(runner, monkeypatch):
    # `antlia` with no area prints its usage and exits 0 -- through the event log.
    spec = jobs.KINDS["plan"]
    monkeypatch.setitem(
        jobs.KINDS,
        "plan",
        jobs.Kind("plan", "", False, spec.clean, lambda f: [sys.executable, "-m", "antlia.cli"]),
    )
    job = runner.start("plan", PLAN)
    finish(runner, job)
    fresh = jobs.Runner(lambda e: None, folder=runner.folder)  # nothing in memory
    (found,) = fresh.recent()
    assert (found["id"], found["state"], found["code"]) == (job.id, "ok", 0)


# -- a fill spends money: it needs a plan of the same thing, just seen -------------


def test_a_fill_without_a_plan_is_refused(runner):
    with pytest.raises(jobs.JobError, match="needs the id of the plan"):
        runner.start("fill", PLAN)


def test_a_fill_behind_a_failed_plan_is_refused(runner, monkeypatch):
    fake_kind(monkeypatch, "plan", "raise SystemExit(1)")
    plan = runner.start("plan", PLAN)
    finish(runner, plan)
    with pytest.raises(jobs.JobError, match="did not finish ok"):
        runner.start("fill", PLAN, plan.id)


def test_a_fill_must_ask_for_what_the_plan_showed(runner, monkeypatch):
    fake_kind(monkeypatch, "plan", "pass")
    plan = runner.start("plan", PLAN)
    finish(runner, plan)
    with pytest.raises(jobs.JobError, match="exactly what the plan showed"):
        runner.start("fill", {**PLAN, "end": "2026-07-31"}, plan.id)


def test_a_stale_plan_confirms_nothing(runner, monkeypatch):
    fake_kind(monkeypatch, "plan", "pass")
    plan = runner.start("plan", PLAN)
    finish(runner, plan)
    request = json.loads((plan.folder / "request.json").read_text())
    request["started"] = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)).isoformat()
    (plan.folder / "request.json").write_text(json.dumps(request))
    with pytest.raises(jobs.JobError, match="older than"):
        runner.start("fill", PLAN, plan.id)


def test_a_fill_behind_its_plan_runs(runner, monkeypatch):
    fake_kind(monkeypatch, "plan", "pass")
    fake_kind(monkeypatch, "fill", "print('filled')")
    plan = runner.start("plan", PLAN)
    finish(runner, plan)
    fill = runner.start("fill", PLAN, plan.id)
    assert finish(runner, fill)["output"] == "filled\n"


@pytest.mark.parametrize("job_id", ["", "../etc", "20261024T181823412-plan/../../x"])
def test_a_job_id_is_matched_never_joined(runner, job_id):
    assert runner.load(job_id) is None and runner.output(job_id) is None


# -- strategy files (vela Decision 31) -----------------------------------------------


def test_a_strategy_file_is_picked_by_name_never_by_path(runner, monkeypatch, tmp_path):
    configs = tmp_path / "config"
    configs.mkdir()
    (configs / "long-call.toml").write_text("label = 'x'\n")
    monkeypatch.setenv("LACAILLE_CONFIG", str(configs))
    assert jobs.strategy_files() == ["long-call.toml"]
    clean = jobs.KINDS["strategy"].clean({"file": "long-call.toml", "envelope": True})
    argv = jobs.KINDS["strategy"].argv(clean)
    assert argv[1:] == ["-m", "vela.run.cli", str(configs / "long-call.toml"), "--envelope"]
    for bad in ("../secrets.toml", str(configs / "long-call.toml"), "missing.toml"):
        with pytest.raises(jobs.JobError, match="strategy files"):
            jobs.KINDS["strategy"].clean({"file": bad})

"""The Databento adapter, against real DBN files and a fake client. No network, no key.

What matters most here is money: a read never reaches the vendor, a fill
never runs unpriced or over budget, and a job already paid for is never
submitted again.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from antlia import auth, history
from antlia.history import databento as adapter
from antlia.history import store
from antlia.history.databento import DatabentoHistory, Job, decode
from antlia.history.errors import IngestFailed, NotCovered, OverBudget
from antlia.history.types import Window

from . import dbn
from .fakes import FakeHistory, install

pytest.importorskip("databento")

D = dt.date
NY = adapter._NY
DAY = D(2026, 3, 3)  # a Tuesday; the previous close is Monday's
PRICE = 0.25  # what the fake bills per request


def occ(expiration: dt.date, right: str, strike: float) -> str:
    return dbn.occ("XYZ", expiration, right, strike)


#: The chain listed on DAY, against a close of 100: two in the universe, one
#: too far out of the money, one too far out in time.
NEAR_C = occ(D(2026, 3, 20), "C", 105.0)
NEAR_P = occ(D(2026, 3, 20), "P", 90.0)
WIDE = occ(D(2026, 3, 20), "C", 130.0)
LONG = occ(D(2026, 12, 18), "C", 100.0)
IDS = {NEAR_C: 11, NEAR_P: 12, WIDE: 13, LONG: 14}


class FakeClient:
    """`databento.Historical`'s surface as the adapter uses it, recording calls."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.calls: list[str] = []
        self.submitted: list[dict[str, Any]] = []
        self.states: list[str] = []
        self.listed: list[dict[str, Any]] = []
        self.range_end = "2026-03-10T00:00:00.000000000Z"
        self.listing = dict(IDS)
        self.metadata = _Part(self, {"get_cost": self._cost, "get_dataset_range": self._range})
        self.batch = _Part(
            self,
            {
                "submit_job": self._submit,
                "list_jobs": lambda **kw: self.listed,
                "get_job_details": self._details,
                "download": self._download,
            },
        )

    def _cost(self, **kw: Any) -> float:
        return PRICE

    def _range(self, **kw: Any) -> dict[str, str]:
        return {"start": "2013-04-01T00:00:00Z", "end": self.range_end}

    def _submit(self, **req: Any) -> dict[str, Any]:
        self.submitted.append(req)
        return {"id": f"JOB-{len(self.submitted)}"}

    def _details(self, job_id: str) -> dict[str, Any]:
        state = self.states.pop(0) if self.states else "done"
        return {"id": job_id, "state": state, "cost_usd": PRICE}

    def _download(self, job_id: str, output_dir: Path) -> list[Path]:
        n = int(job_id.split("-")[1]) - 1
        req = self.submitted[n] if n < len(self.submitted) else self.listed[0]
        target = Path(output_dir) / job_id / f"{job_id}.{req['schema']}.dbn.zst"
        return [self._write(target, req)]

    def _write(self, target: Path, req: dict[str, Any]) -> Path:
        start = dt.datetime.fromisoformat(req["start"])
        end = dt.datetime.fromisoformat(req["end"])
        if req["schema"] == "definition":
            at = start + dt.timedelta(hours=5)
            records = [dbn.definition(o, i, at) for o, i in self.listing.items()]
            return dbn.write(
                target,
                "definition",
                records,
                symbols=req["symbols"],
                start=start,
                end=end,
                stype_in="parent",
            )
        at = dt.datetime.combine(start.astimezone(NY).date(), dt.time(10, 0), NY)
        records = []
        for k, symbol in enumerate(req["symbols"]):
            when = at + dt.timedelta(seconds=k)
            if req["schema"] == "tcbbo":
                records.append(dbn.trade(IDS[symbol], when, 1.55, 2, 1.5, 1.6))
            else:
                records.append(dbn.quote(IDS[symbol], when, 1.5, 1.6))
        return dbn.write(
            target,
            req["schema"],
            records,
            symbols=req["symbols"],
            start=start,
            end=end,
            mappings={s: IDS[s] for s in req["symbols"]},
        )


class _Part:
    def __init__(self, owner: FakeClient, calls: dict[str, Any]) -> None:
        self._owner = owner
        self._calls = calls

    def __getattr__(self, name: str) -> Any:
        fn = self._calls[name]

        def call(*args: Any, **kw: Any) -> Any:
            self._owner.calls.append(name)
            return fn(*args, **kw)

        return call


@pytest.fixture
def client(monkeypatch, tmp_path):
    fake = FakeClient(tmp_path)
    real = auth.session

    @contextlib.contextmanager
    def session(source, *args, **kwargs):
        if source == "databento":
            yield fake
        else:
            with real(source, *args, **kwargs) as handle:
                yield handle

    monkeypatch.setattr(auth, "session", session)
    monkeypatch.setenv("ANTLIA_DATABENTO_API_KEY", "db-" + "x" * 29)
    monkeypatch.setenv("ANTLIA_DATABENTO_BUDGET_USD", "10")
    history.register("databento", DatabentoHistory(wait=5, poll=0))
    install(FakeHistory(close=100.0))
    return fake


def entries(base: Path, table: str) -> list[dict[str, Any]]:
    """The ledger's entries for one table, read straight from its files."""
    files = sorted(store.ledger_dir(base).glob("*.parquet"))
    rows = [r for f in files for r in pq.read_table(f).to_pylist()]
    return [r for r in rows if r["table"] == table]


def held(tmp_path: Path) -> None:
    """The prerequisites of a tick plan: last week's closes and DAY's chain."""
    history.fill(
        "equity_eod", "XYZ", DAY - dt.timedelta(days=7), DAY, source="fake", store=tmp_path
    )
    plan = history.plan("option_contract", "XYZ", DAY, DAY, store=tmp_path)
    history.fill("option_contract", "XYZ", DAY, DAY, store=tmp_path, confirm_cost=plan.cost)


# -- option_contract ------------------------------------------------------


def test_a_contract_fill_is_priced_submitted_once_and_recorded(client, tmp_path):
    plan = history.plan("option_contract", "XYZ", DAY, DAY, store=tmp_path)
    assert plan.cost == PRICE
    report = history.fill("option_contract", "XYZ", DAY, DAY, store=tmp_path, confirm_cost=PRICE)
    assert report.rows == len(IDS)

    (req,) = client.submitted
    assert req["symbols"] == ["XYZ.OPT"]
    assert req["stype_in"] == "parent"
    assert req["schema"] == "definition"

    (entry,) = entries(tmp_path, "option_contract")
    detail = json.loads(entry["detail"])
    assert detail == {"job_id": "JOB-1", "estimate_usd": PRICE, "cost_usd": PRICE}
    assert (tmp_path / "vendor" / "databento" / "JOB-1").is_dir()
    assert (tmp_path / "vendor" / "databento" / "jobs" / "JOB-1.json").is_file()

    out = history.option_contract("XYZ", DAY, DAY, store=tmp_path).to_pydict()
    assert sorted(out["occ"]) == sorted(IDS)
    assert set(out["date"]) == {DAY}


def test_no_budget_means_no_spending(client, tmp_path, monkeypatch):
    monkeypatch.delenv("ANTLIA_DATABENTO_BUDGET_USD")
    with pytest.raises(OverBudget, match="no budget"):
        history.fill("option_contract", "XYZ", DAY, DAY, store=tmp_path, confirm_cost=PRICE)
    assert client.submitted == []


def test_a_read_never_reaches_the_vendor(client, tmp_path):
    with pytest.raises(NotCovered, match="option_contract"):
        history.option_trade_quote("XYZ", DAY, DAY, store=tmp_path)
    with pytest.raises(NotCovered):
        history.option_contract("XYZ", DAY, DAY, store=tmp_path, fetch=True)
    assert client.calls == []


# -- the universe ---------------------------------------------------------


def test_the_universe_is_chosen_from_the_store(client, tmp_path):
    held(tmp_path)
    plan = history.plan("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path)
    (request,) = plan.requests
    assert isinstance(request.scope, Job)
    assert request.scope.symbols == tuple(sorted([NEAR_C, NEAR_P]))
    assert request.scope.key == adapter.universe_key([NEAR_C, NEAR_P], 60, 0.15, None)
    assert request.scope.key.startswith("dte60-k15:")


def test_a_tick_plan_without_its_closes_names_them(client, tmp_path):
    plan = history.plan("option_contract", "XYZ", DAY, DAY, store=tmp_path)
    history.fill("option_contract", "XYZ", DAY, DAY, store=tmp_path, confirm_cost=plan.cost)
    with pytest.raises(NotCovered, match="equity_eod"):
        history.plan("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path)


def test_a_tick_plan_without_the_chain_names_it(client, tmp_path):
    with pytest.raises(NotCovered, match="option_contract"):
        history.plan("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path)
    assert "submit_job" not in client.calls


def test_a_day_with_nothing_listed_costs_nothing(client, tmp_path):
    """A holiday: the chain lists nothing, so the tick table buys nothing."""
    held(tmp_path)
    holiday = DAY + dt.timedelta(days=1)
    client.listing = {}
    plan = history.plan("option_contract", "XYZ", holiday, holiday, store=tmp_path)
    history.fill("option_contract", "XYZ", holiday, holiday, store=tmp_path, confirm_cost=plan.cost)
    submitted = len(client.submitted)

    ticks = history.plan("option_trade_quote", "XYZ", holiday, holiday, store=tmp_path)
    assert ticks.cost == 0.0
    report = history.fill(
        "option_trade_quote", "XYZ", holiday, holiday, store=tmp_path, confirm_cost=0.0
    )
    assert report.empty == 1
    assert len(client.submitted) == submitted


# -- ticks ----------------------------------------------------------------


def test_a_tick_fill_reads_back_through_the_same_universe(client, tmp_path):
    held(tmp_path)
    plan = history.plan("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path)
    history.fill("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path, confirm_cost=plan.cost)
    req = client.submitted[-1]
    assert req["schema"] == "tcbbo"
    assert req["symbols"] == sorted([NEAR_C, NEAR_P])
    assert dt.datetime.fromisoformat(req["start"]) == dt.datetime.combine(DAY, dt.time(), NY)

    client.calls.clear()
    out = history.option_trade_quote("XYZ", DAY, DAY, store=tmp_path).to_pylist()
    assert client.calls == [], "a covered read opened a session"
    assert len(out) == 2
    assert {r["strike"] for r in out} == {105.0, 90.0}
    assert {r["date"] for r in out} == {DAY}
    assert out[0]["price"] == pytest.approx(1.55)
    assert out[0]["venue"] == "XISX"


def test_a_wider_universe_on_the_same_day_is_not_covered(client, tmp_path):
    held(tmp_path)
    plan = history.plan("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path)
    history.fill("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path, confirm_cost=plan.cost)
    again = history.plan("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path)
    assert again.requests == ()
    wider = history.plan("option_trade_quote", "XYZ", DAY, DAY, store=tmp_path, band=0.35)
    (request,) = wider.requests
    assert isinstance(request.scope, Job)
    assert WIDE in request.scope.symbols
    with pytest.raises(NotCovered):
        history.option_trade_quote("XYZ", DAY, DAY, store=tmp_path, band=0.35)


def test_a_streamed_fill_is_one_write(client, tmp_path, monkeypatch):
    monkeypatch.setattr(adapter, "BATCH_ROWS", 1)
    held(tmp_path)
    plan = history.plan("option_quote_tick", "XYZ", DAY, DAY, store=tmp_path)
    report = history.fill(
        "option_quote_tick", "XYZ", DAY, DAY, store=tmp_path, confirm_cost=plan.cost
    )
    assert report.rows == 2
    assert len({e["write_id"] for e in entries(tmp_path, "option_quote_tick")}) == 1


# -- jobs -----------------------------------------------------------------


def request(tmp_path: Path) -> dict[str, Any]:
    src = DatabentoHistory()
    return src.request("option_contract", "XYZ", Window(DAY, DAY), Job(store=tmp_path))


def test_a_recorded_job_is_never_submitted_again(client, tmp_path):
    src = DatabentoHistory()
    req = request(tmp_path)
    first = src.job(tmp_path, req)
    second = src.job(tmp_path, req)
    assert first == second
    assert len(client.submitted) == 1


def test_a_job_databento_lists_is_adopted_not_resubmitted(client, tmp_path):
    req = request(tmp_path)
    client.listed = [
        {
            "id": "JOB-9",
            "dataset": req["dataset"],
            "schema": req["schema"],
            "stype_in": req["stype_in"],
            "symbols": ",".join(req["symbols"]),
            "start": req["start"].replace("+00:00", ".000000000Z"),
            "end": req["end"],
        }
    ]
    assert DatabentoHistory().job(tmp_path, req) == "JOB-9"
    assert client.submitted == []
    assert [r["job_id"] for r in adapter.jobs(tmp_path)] == ["JOB-9"]


def test_an_old_record_does_not_stop_a_new_job(client, tmp_path):
    req = request(tmp_path)
    adapter.write_job(
        tmp_path, "JOB-OLD", req, submitted=dt.datetime.now(dt.UTC) - dt.timedelta(days=31)
    )
    assert DatabentoHistory().job(tmp_path, req) == "JOB-1"


def test_an_expired_job_fails_loudly(client):
    client.states = ["expired"]
    with pytest.raises(IngestFailed, match="expired"):
        DatabentoHistory(poll=0).wait("JOB-1")


def test_a_slow_job_is_a_transient_failure_that_resumes(client):
    client.states = ["queued"] * 50
    with pytest.raises(IngestFailed, match="resumes it without paying again"):
        DatabentoHistory(wait=0, poll=0).wait("JOB-1")


# -- horizons -------------------------------------------------------------


def test_latest_is_a_clock_rule_that_calls_nobody(client):
    today = dt.datetime.now(NY).date()
    assert DatabentoHistory().latest("option_quote_tick") == today - dt.timedelta(days=1)
    assert client.calls == []


def test_a_day_databento_has_not_finished_is_not_bought(client, tmp_path):
    client.range_end = "2026-03-03T12:00:00.000000000Z"
    with pytest.raises(IngestFailed, match="not complete yet"):
        DatabentoHistory().fetch("option_contract", "XYZ", Window(DAY, DAY), Job(store=tmp_path))
    assert client.submitted == []


def test_earliest_is_packet_capture():
    assert DatabentoHistory().earliest("option_trade_quote") == D(2023, 3, 28)


# -- decoding and constants ----------------------------------------------


def test_decoding_keeps_the_vendor_order_and_names_each_contract(tmp_path):
    at = dt.datetime(2026, 3, 3, 15, tzinfo=dt.UTC)
    records = [dbn.quote(12, at, 1.0, 1.1), dbn.quote(11, at - dt.timedelta(seconds=1), 2.0, 2.1)]
    path = dbn.write(
        tmp_path / "q.dbn.zst",
        "cmbp-1",
        records,
        symbols=[NEAR_C, NEAR_P],
        start=at,
        end=at + dt.timedelta(hours=1),
        mappings={NEAR_C: 11, NEAR_P: 12},
    )
    reader = decode([path], symbol="XYZ", scope="s")
    assert reader is not None
    table = reader.read_all()
    assert table.column("raw_symbol").to_pylist() == [NEAR_P, NEAR_C]
    assert table.column("ts_event").to_pylist()[0] > table.column("ts_event").to_pylist()[1]
    assert not any(n.startswith("_reserved") for n in table.column_names)
    assert "length" not in table.column_names


def test_a_file_with_no_records_decodes_to_nothing(tmp_path):
    at = dt.datetime(2026, 3, 3, tzinfo=dt.UTC)
    path = dbn.write(tmp_path / "e.dbn", "tcbbo", [], symbols=[], start=at, end=at)
    assert decode([path], symbol="XYZ", scope="s") is None


def test_the_venue_map_is_the_sdks_own():
    databento = pytest.importorskip("databento")
    sdk = {
        p.to_int(): str(p.venue) for p in databento.Publisher if p.value.startswith("OPRA.PILLAR.")
    }
    assert sdk == adapter.VENUES


def test_instants_with_nanoseconds_parse():
    got = adapter._parse_instant("2026-03-03T05:00:00.123456789Z")
    assert got == dt.datetime(2026, 3, 3, 5, 0, 0, 123456, tzinfo=dt.UTC)


def test_the_universe_key_names_its_shape():
    key = adapter.universe_key([NEAR_P, NEAR_C], 45, 0.2, 7)
    assert key.startswith("dte45-k20-min7:")
    assert key == adapter.universe_key([NEAR_C, NEAR_P], 45, 0.2, 7)

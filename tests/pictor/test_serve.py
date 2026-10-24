"""`pictor serve` and the payload it serves: a whitelist of routes, read-only, live."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from pictor import payload, serve


def write_run(root, name="aapl/20261024T115900Z", *, gated=True):
    folder = root / name
    folder.mkdir(parents=True)
    summary = {
        "schema": 1,
        "run_at": "2026-10-24T11:59:00+00:00",
        "data": {"symbol": "AAPL", "start": "2025-09-02", "end": "2025-09-04"},
        "engine": {"initial_cash": 100000.0, "cash_rate": 0.04},
        "strategy": {"name": "Vertical(P 0.95x w5)"},
        "results": {
            "trades": {"n": 3, "total_pnl": 120.0, "t_stat": 1.1},
            "curve": {"excess_return": 0.004, "sharpe": None},
        },
        "quality": {"sessions": 3},
        "invocation": {"argv": ["AAPL"], "args": {"label": None}},
    }
    if gated:
        summary["null"] = {"trades": {"n": 5, "total_pnl": -40.0}, "curve": None}
    (folder / "summary.json").write_text(json.dumps(summary))
    (folder / "equity.csv").write_text(
        "date,equity,interest,spot\n"
        "2025-09-02,100000,0,229.7\n2025-09-03,100060,10,230.1\n2025-09-04,100140,20,231.0\n"
    )
    return folder


@pytest.fixture
def runs(tmp_path):
    root = tmp_path / "runs"
    write_run(root)
    return root


def test_a_run_row_carries_its_figures_and_its_null(runs):
    (row,) = payload.vela_section(runs)["runs"]
    assert row["id"] == "aapl/20261024T115900Z"
    assert (row["trades"], row["net"], row["null_net"]) == (3, 120.0, -40.0)
    assert row["sharpe"] is None  # absent stays absent, never 0
    assert row["studies"] == ["quality"]


def test_an_ungated_run_has_no_null(tmp_path):
    root = tmp_path / "runs"
    write_run(root, gated=False)
    (row,) = payload.vela_section(root)["runs"]
    assert row["null_net"] is None


def test_run_detail_reads_trading_pnl_through_the_allowlist(runs):
    detail = payload.run_detail("aapl/20261024T115900Z", runs)
    # equity less cumulative interest less starting cash; `spot` is never read.
    assert detail["pnl"] == [["2025-09-02", 0.0], ["2025-09-03", 50.0], ["2025-09-04", 120.0]]


@pytest.mark.parametrize("name", ["", "aapl", "../runs/aapl/20261024T115900Z", "/etc/passwd"])
def test_a_run_id_is_matched_never_joined(runs, name):
    assert payload.run_detail(name, runs) is None


def test_an_empty_store_is_an_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTLIA_STORE", str(tmp_path / "store"))
    section = payload.antlia_section()
    assert section["holdings"] == [] and "error" not in section


@pytest.fixture
def server(runs, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTLIA_STORE", str(tmp_path / "store"))
    hub = serve.Hub(lambda: payload.build(served=True, runs_root=runs))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.handler_for(hub, runs))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield hub, f"http://127.0.0.1:{httpd.server_address[1]}/"
    httpd.shutdown()
    httpd.server_close()


def get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.status, r.headers["Content-Type"], r.read()


def test_the_routes_answer(server):
    _, url = server
    status, kind, body = get(url)
    assert status == 200 and kind.startswith("text/html") and b'"served": true' in body
    state = json.loads(get(url + "api/state")[2])
    assert state["served"] is True and state["vela"]["runs"][0]["id"] == "aapl/20261024T115900Z"
    detail = json.loads(get(url + "api/run?name=aapl/20261024T115900Z")[2])
    assert len(detail["pnl"]) == 3


@pytest.mark.parametrize("path", ["favicon.ico", "api/run?name=../../etc", "_web/index.html", ".."])
def test_anything_else_is_404(server, path):
    _, url = server
    with pytest.raises(urllib.error.HTTPError) as caught:
        get(url + path)
    assert caught.value.code == 404
    caught.value.close()


def test_the_event_stream_carries_what_the_hub_sends(server):
    hub, url = server
    with urllib.request.urlopen(url + "api/events", timeout=5) as stream:
        assert stream.readline() == b": connected\n"
        stream.readline()
        hub.send("reload")
        assert stream.readline() == b"event: reload\n"


def test_the_watcher_sees_a_new_run(runs, tmp_path):
    hub = serve.Hub(dict)
    watcher = serve.Watcher(hub, runs_root=runs, store_dirs=(tmp_path / "ledger",))
    before = watcher.data()
    write_run(runs, "aapl/20261024T120000Z")
    assert watcher.data() != before


def test_rows_route_answers_a_search_and_refuses_a_bad_one(server, monkeypatch):
    _, url = server
    from pictor import browse

    monkeypatch.setattr(browse, "eq_rows", lambda symbol, start, end: {"query": {"symbol": symbol}})
    assert json.loads(get(url + "api/rows?table=eq&symbol=AAPL&start=")[2]) == {"query": {"symbol": "AAPL"}}
    with pytest.raises(urllib.error.HTTPError) as caught:
        get(url + "api/rows?table=option&strike_lo=abc")
    assert caught.value.code == 400
    caught.value.close()
    with pytest.raises(urllib.error.HTTPError) as caught:
        get(url + "api/rows?table=trades")
    assert caught.value.code == 404
    caught.value.close()


def test_the_integrity_check_runs_on_request_and_once_at_a_time(runs):
    gate = threading.Event()

    def check():
        gate.wait(5)
        return {"state": "done", "problems": []}

    hub = serve.Hub(dict, check=check)
    assert hub.payload["integrity"] == {"state": "not checked"}
    assert hub.start_check() is True
    assert hub.payload["integrity"]["state"] == "running"
    assert hub.start_check() is False  # one at a time
    gate.set()
    for _ in range(100):
        if hub.payload["integrity"]["state"] == "done":
            break
        threading.Event().wait(0.02)
    assert hub.payload["integrity"] == {"state": "done", "problems": []}

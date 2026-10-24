from __future__ import annotations

import contextlib
import logging

import pytest

from antlia import auth
from antlia.auth.base import Provider
from antlia.auth.errors import ConnectionFailed, MissingExtra, UnknownSource
from antlia.auth.spec import Field, SourceSpec


class FakeClient:
    def __init__(self, cred, limiter):
        self.cred = cred
        self.limiter = limiter
        self.alive = True
        self.closed = 0

    def close(self):
        self.alive = False
        self.closed += 1


class FakeProvider(Provider):
    spec = SourceSpec(
        name="fake",
        fields=(
            Field("api_key", secret=True),
            Field("port", required=False, default=1, cast=int),
            Field("rate_limit", required=False, cast=float),
        ),
        profiles=True,
        default_profile="live",
        identity=("api_key", "port"),
        rate=5.0,
    )

    def __init__(self):
        self.connects = 0

    def connect(self, cred, limiter):
        self.connects += 1
        return FakeClient(cred, limiter)

    def disconnect(self, handle):
        handle.close()

    def healthy(self, handle):
        return handle.alive


@pytest.fixture
def fake(monkeypatch, config):
    config('[fake]\napi_key = "k"\n')
    provider = FakeProvider()
    auth.register("fake", provider)
    return provider


def test_session_yields_the_vendor_client(fake):
    with auth.session("fake") as client:
        assert isinstance(client, FakeClient)
        assert client.cred["api_key"] == "k"


def test_same_identity_reuses_one_connection(fake):
    with auth.session("fake") as a, auth.session("fake") as b:
        assert a is b
    assert fake.connects == 1


def test_connection_outlives_the_with_block(fake):
    with auth.session("fake") as first:
        pass
    with auth.session("fake") as second:
        assert second is first
    assert fake.connects == 1


def test_different_identity_gets_its_own_connection(fake):
    with auth.session("fake") as a, auth.session("fake", port=2) as b:
        assert a is not b
    assert fake.connects == 2


def test_dead_handle_is_replaced(fake):
    with auth.session("fake") as first:
        first.alive = False
    with auth.session("fake") as second:
        assert second is not first
    assert fake.connects == 2


def test_close_disconnects_and_close_is_idempotent(fake):
    with auth.session("fake") as client:
        pass
    assert auth.close("fake") == 1
    assert client.closed == 1
    assert auth.close("fake") == 0


def test_close_leaves_a_session_that_is_in_use(fake):
    with auth.session("fake") as client:
        assert auth.close("fake") == 0
        assert client.alive


def test_close_all_takes_everything(fake):
    with auth.session("fake"), auth.session("fake", port=2):
        pass
    assert auth.close_all() == 2
    assert auth.open_sessions() == []


def test_open_sessions_reports_refcounts(fake):
    with auth.session("fake"):
        assert auth.open_sessions() == [("fake", "live", 1)]


def test_credential_does_not_connect(fake):
    cred = auth.credential("fake")
    assert cred["api_key"] == "k"
    assert fake.connects == 0


def test_adapter_exceptions_surface_as_connection_failed(monkeypatch, fake):
    monkeypatch.setattr(
        FakeProvider, "connect", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    with pytest.raises(ConnectionFailed, match="boom"), auth.session("fake"):
        pass


def test_rate_limit_from_config_overrides_the_spec(config):
    config('[fake]\napi_key = "k"\nrate_limit = 0.25\n')
    auth.register("fake", FakeProvider())
    with auth.session("fake") as client:
        assert client.limiter.rate == 0.25


def test_limiter_available_without_credentials():
    auth.register("fake", FakeProvider())
    assert auth.limiter("fake").rate == 5.0


def test_unknown_source_lists_what_is_registered():
    with pytest.raises(UnknownSource, match="ibkr"):
        auth.credential("nope")


def test_missing_sdk_names_the_extra():
    class Needy(Provider):
        spec = SourceSpec(name="needy", extra="needy", package="no_such_pkg")

        def connect(self, cred, limiter):
            return self.require("no_such_pkg")

    auth.register("needy", Needy())
    with pytest.raises(MissingExtra, match=r"antlia\[needy\]"), auth.session("needy"):
        pass


class TestThreadSafety:
    """Pooling plus threads: a shared single-threaded client must be queued."""

    def source(self, thread_safe):
        class Provider(auth.Provider):
            spec = auth.SourceSpec(
                name="single",
                fields=(auth.Field("api_key", secret=True),),
                identity=("api_key",),
                thread_safe=thread_safe,
            )

            def connect(self, cred, limiter):
                return object()

        auth.register("single", Provider())

    def overlap(self, name):
        """How many threads were inside the with-block simultaneously."""
        import threading

        inside = 0
        peak = 0
        guard = threading.Lock()
        barrier = threading.Barrier(4, timeout=5)

        def worker():
            nonlocal inside, peak
            with auth.session(name):
                with guard:
                    inside += 1
                    peak = max(peak, inside)
                # Serialised sources never all arrive; the timeout is the
                # expected outcome there, not a failure.
                with contextlib.suppress(threading.BrokenBarrierError):
                    barrier.wait()
                with guard:
                    inside -= 1

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        return peak

    def test_a_thread_safe_source_is_shared_freely(self, config):
        config('[single]\napi_key = "k"\n')
        self.source(thread_safe=True)
        assert self.overlap("single") > 1

    def test_a_single_threaded_source_is_held_exclusively(self, config):
        # Four concurrent IBKR snapshots deadlocked before this; serialising
        # turns that into a queue.
        config('[single]\napi_key = "k"\n')
        self.source(thread_safe=False)
        assert self.overlap("single") == 1

    def test_nesting_on_one_thread_still_works(self, config):
        # The lock is re-entrant: a plain Lock would deadlock a caller that
        # opens a session inside another one.
        config('[single]\napi_key = "k"\n')
        self.source(thread_safe=False)
        with auth.session("single") as outer, auth.session("single") as inner:
            assert outer is inner

    def test_ibkr_declares_itself_single_threaded(self):
        assert auth.provider("ibkr").spec.thread_safe is False
        assert auth.provider("trading212").spec.thread_safe is True


class VerifyingProvider(FakeProvider):
    """A source whose socket opens long before the session is usable.

    Modelled on IBKR's gateway, which accepts the connection while IBC is still
    logging in -- `connect()` succeeds and the session is still worthless.
    """

    spec = SourceSpec(
        name="verifying",
        fields=(Field("api_key", secret=True),),
        identity=("api_key",),
        rate=5.0,
    )

    def __init__(self):
        super().__init__()
        self.usable = True
        self.verifies = 0

    def verify(self, handle):
        self.verifies += 1
        if not self.usable:
            raise ConnectionFailed("verifying", "connected but still logging in")
        return "usable"


@pytest.fixture
def verifying(config):
    config('[verifying]\napi_key = "k"\n')
    provider = VerifyingProvider()
    auth.register("verifying", provider)
    return provider


def test_verify_returns_the_providers_note(verifying):
    assert auth.verify("verifying") == "usable"


def test_verify_raises_when_the_session_is_open_but_useless(verifying):
    verifying.usable = False
    with pytest.raises(ConnectionFailed, match="still logging in"):
        auth.verify("verifying")


def test_verify_reuses_the_pooled_connection(verifying):
    """Verifying a source you are about to read must not cost a second connect."""
    with auth.session("verifying"):
        auth.verify("verifying")
    assert verifying.connects == 1
    assert verifying.verifies == 1


def test_verify_defaults_to_the_providers_own_answer(fake):
    """A source that defines no check says so rather than claiming success."""
    assert "no verification defined" in auth.verify("fake")


def logged(caplog):
    return [(r.kind, r.data["source"]) for r in caplog.records if hasattr(r, "kind")]


def test_a_session_is_logged_when_it_opens_and_when_it_closes(fake, caplog):
    caplog.set_level(logging.INFO, logger="antlia")
    with auth.session("fake"):
        pass
    with auth.session("fake"):  # pooled: no second connect
        pass
    auth.close("fake")
    assert logged(caplog) == [("auth.connect", "fake"), ("auth.disconnect", "fake")]
    assert caplog.records[0].data["profile"] == "live"


def test_a_refused_connection_is_logged_then_raised(fake, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="antlia")

    def refuse(cred, limiter):
        raise OSError("connection refused")

    monkeypatch.setattr(fake, "connect", refuse)
    with pytest.raises(ConnectionFailed), auth.session("fake"):
        pass
    (record,) = caplog.records
    assert (record.kind, record.levelname) == ("auth.connect_failed", "WARNING")
    assert record.data["error"] == "ConnectionFailed" and "connection refused" in record.msg


# -- one session per account, across processes (SourceSpec.one_session) -----


HOLD = """
import os, sys, time
from antlia.auth import sessionlock
held = sessionlock.acquire("fake")
print("held", flush=True)
time.sleep(30)
"""


@pytest.fixture
def exclusive(fake, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(fake, "spec", replace(fake.spec, one_session=True))
    return fake


def holder():
    import subprocess
    import sys

    proc = subprocess.Popen([sys.executable, "-c", HOLD], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_a_second_process_is_refused_and_told_who_holds_it(exclusive):
    from antlia.auth import SessionBusy

    proc = holder()
    try:
        with pytest.raises(SessionBusy, match=f"pid {proc.pid}"), auth.session("fake"):
            pass
        assert exclusive.connects == 0  # nothing reached the vendor
    finally:
        proc.kill()
        proc.wait()
    # The kernel dropped the dead holder's lock: no stale lock to clear.
    with auth.session("fake"):
        pass
    assert exclusive.connects == 1


def test_the_lock_is_held_while_pooled_and_dropped_on_close(exclusive):
    import subprocess
    import sys

    probe = "from antlia.auth import sessionlock; sessionlock.acquire('fake')"
    with auth.session("fake"):
        pass
    busy = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert "SessionBusy" in busy.stderr  # pooled after the with block: still ours
    auth.close("fake")
    assert subprocess.run([sys.executable, "-c", probe]).returncode == 0


def test_a_failed_connect_lets_go_of_the_lock(exclusive, monkeypatch):
    import subprocess
    import sys

    def refuse(cred, limiter):
        raise OSError("refused")

    monkeypatch.setattr(exclusive, "connect", refuse)
    with pytest.raises(ConnectionFailed), auth.session("fake"):
        pass
    probe = "from antlia.auth import sessionlock; sessionlock.acquire('fake')"
    assert subprocess.run([sys.executable, "-c", probe]).returncode == 0


def test_a_source_without_the_flag_takes_no_lock(fake, tmp_path):
    with auth.session("fake"):
        pass
    from antlia.auth import sessionlock

    assert not sessionlock.path_for("fake").exists()

"""The Databento provider, offline: the key it uses, the budget it reads, the verify.

No test here reaches Databento. The client is replaced by a fake module, and
the claim under test is what antlia does with it: the key comes from antlia's
own resolution (never the SDK's `$DATABENTO_API_KEY` fallback), the budget is
a non-negative number or absent, and `verify()` is one metadata call.
"""

from __future__ import annotations

import sys
import types

import pytest

from antlia import auth
from antlia.auth.credentials import resolve
from antlia.auth.databento import OPRA, DatabentoProvider
from antlia.auth.errors import ConnectionFailed, InvalidCredential, MissingCredential


class FakeMetadata:
    def __init__(self, datasets):
        self.datasets = datasets
        self.calls = 0

    def list_datasets(self):
        self.calls += 1
        return list(self.datasets)


class FakeHistorical:
    built: list[FakeHistorical] = []

    def __init__(self, key=None):
        self.key = key
        self.metadata = FakeMetadata([OPRA, "XNAS.ITCH"])
        FakeHistorical.built.append(self)


@pytest.fixture
def sdk(monkeypatch):
    FakeHistorical.built = []
    module = types.ModuleType("databento")
    module.Historical = FakeHistorical  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databento", module)
    return module


def test_the_key_is_required_and_never_left_to_the_sdk(monkeypatch):
    # The SDK would read $DATABENTO_API_KEY when given None. antlia refuses
    # before that can happen, so the key has exactly one home.
    monkeypatch.setenv("DATABENTO_API_KEY", "db-from-the-sdk-variable")
    with pytest.raises(MissingCredential):
        resolve(DatabentoProvider.spec, None, {})


def test_connect_passes_the_resolved_key(sdk, monkeypatch):
    monkeypatch.setenv("ANTLIA_DATABENTO_API_KEY", "db-abc")
    with auth.session("databento") as client:
        assert client.key == "db-abc"


def test_the_budget_is_read_from_the_config(config):
    config('[databento]\napi_key = "db-abc"\nbudget_usd = 25\n')
    assert resolve(DatabentoProvider.spec, None, {})["budget_usd"] == 25.0


def test_no_budget_resolves_to_none(config):
    config('[databento]\napi_key = "db-abc"\n')
    assert resolve(DatabentoProvider.spec, None, {}).get("budget_usd") is None


def test_a_negative_budget_is_refused(config):
    config('[databento]\napi_key = "db-abc"\nbudget_usd = -1\n')
    with pytest.raises(InvalidCredential):
        resolve(DatabentoProvider.spec, None, {})


def test_verify_is_one_metadata_call(sdk):
    handle = FakeHistorical(key="db-abc")
    out = DatabentoProvider().verify(handle)
    assert OPRA in out
    assert handle.metadata.calls == 1


def test_verify_fails_when_opra_is_not_listed(sdk):
    handle = FakeHistorical(key="db-abc")
    handle.metadata = FakeMetadata(["XNAS.ITCH"])
    with pytest.raises(ConnectionFailed, match=OPRA):
        DatabentoProvider().verify(handle)


def test_a_missing_sdk_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "databento", None)
    monkeypatch.setenv("ANTLIA_DATABENTO_API_KEY", "db-abc")
    with pytest.raises(Exception, match="databento"), auth.session("databento"):
        pass

"""Suite-wide: no test writes to the real event log (root rule 9).

The handler resolves `LACAILLE_LOG` on every write, so pointing it at a temp
dir isolates a test even after an earlier one installed the handler.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_event_log(tmp_path_factory, monkeypatch):
    path = tmp_path_factory.mktemp("eventlog")
    monkeypatch.setenv("LACAILLE_LOG", str(path))
    monkeypatch.delenv("LACAILLE_SESSION", raising=False)
    return path

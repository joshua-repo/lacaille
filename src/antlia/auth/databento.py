"""Databento, via its Python client. Historical only; billed per byte.

`connect()` yields the vendor's own `databento.Historical`, built with the key
antlia resolved. The SDK would fall back to `$DATABENTO_API_KEY` when given no
key; antlia never lets it, so `~/.antlia/credentials.toml` (or
`$ANTLIA_DATABENTO_API_KEY`) stays the one place the key comes from.

Facts that cost time to rediscover:

- **Constructing the client does not authenticate.** It is an HTTP client; a
  wrong key fails on the first call. `verify()` is that first call, and it is
  a metadata call, which Databento does not bill.
- **Every data request is billed per byte**, which is why this source also
  carries a spending cap, `budget_usd`. It is not a secret, but it lives here
  because, like `rate_limit`, it belongs to the account and not to any caller.
  No budget means no spending at all (`history`'s guard), never "unlimited".
- The key is a 32-character string starting `db-`.

Get a key at https://databento.com (Portal -> API keys).
"""

from __future__ import annotations

from typing import Any

from antlia.auth.base import Provider
from antlia.auth.credentials import Credential
from antlia.auth.errors import ConnectionFailed
from antlia.auth.ratelimit import Limiter
from antlia.auth.spec import Field, SourceSpec

#: The dataset antlia reads; the verify proves the key may list it.
OPRA = "OPRA.PILLAR"


def _money(raw: object) -> float:
    value = float(str(raw))
    if value < 0:
        raise ValueError(f"a budget cannot be negative: {raw!r}")
    return value


class DatabentoProvider(Provider):
    spec = SourceSpec(
        name="databento",
        fields=(
            Field("api_key", secret=True, doc="from the Databento portal; starts 'db-'"),
            Field(
                "budget_usd",
                required=False,
                cast=_money,
                doc="the most this store may ever spend at Databento; unset means nothing",
            ),
            Field("rate_limit", required=False, cast=float, doc="calls/sec override"),
        ),
        extra="databento",
        package="databento",
        identity=("api_key",),
        # Databento publishes no per-key request rate for historical metadata;
        # a gentle default keeps a fill's polling loop from hammering it.
        rate=5.0,
        burst=5,
        doc="Databento historical market data (OPRA options ticks). Billed per byte.",
    )

    def connect(self, cred: Credential, limiter: Limiter) -> Any:
        databento = self.require("databento")
        try:
            return databento.Historical(key=cred["api_key"])
        except Exception as exc:
            raise ConnectionFailed("databento", f"{type(exc).__name__}: {exc}") from exc

    def verify(self, handle: Any) -> str:
        try:
            datasets = handle.metadata.list_datasets()
        except Exception as exc:
            raise ConnectionFailed("databento", f"{type(exc).__name__}: {exc}") from exc
        if OPRA not in datasets:
            raise ConnectionFailed(
                "databento", f"the key works but does not list {OPRA} ({len(datasets)} datasets)"
            )
        return f"{len(datasets)} datasets, {OPRA} among them (metadata only, not billed)"

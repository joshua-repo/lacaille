"""Rule 1: puppis's socket carries orders and their reports, never a market-data request.

import-linter cannot see this -- the SDK is loaded through importlib and the
calls are attribute lookups -- so it is read from the source. The names are
IBKR's market-data requests in both `ib_async` and `ibapi` spelling; an
`...Async` variant matches by prefix. A puppis that needs a price asks antlia.
"""

from __future__ import annotations

import re
from pathlib import Path

import puppis

MARKET_DATA = (
    "reqMktData",
    "reqTickers",
    "reqTickByTickData",
    "reqRealTimeBars",
    "reqMktDepth",
    "reqHistoricalData",
    "reqHistoricalTicks",
    "reqHistoricalSchedule",
    "reqHeadTimeStamp",
    "reqHistogramData",
    "reqSecDefOptParams",
    "reqScannerData",
    "reqScannerSubscription",
    "reqFundamentalData",
    "reqHistoricalNews",
    "reqNewsArticle",
    "calculateImpliedVolatility",
    "calculateOptionPrice",
)

PATTERN = re.compile(r"\b(" + "|".join(MARKET_DATA) + r")\w*")


def test_puppis_names_no_market_data_request():
    root = Path(puppis.__file__).parent
    found = [
        f"{path.relative_to(root)}:{n}: {m.group(0)}"
        for path in sorted(root.rglob("*.py"))
        for n, line in enumerate(path.read_text().splitlines(), 1)
        for m in PATTERN.finditer(line)
    ]
    assert not found, "market data goes through antlia:\n" + "\n".join(found)


def test_the_pattern_catches_an_async_variant():
    assert PATTERN.search("await ib.reqHistoricalDataAsync(contract)")
    assert not PATTERN.search("ib.reqPositions(); ib.reqExecutions()")

"""A deterministic synthetic market rich enough to exercise every strategy path.

Nine months of sessions over a seeded walk with a sharp sell-off in the
middle (stops fire), a volatility that swings between calm and stressed (an
IV-rank gate opens and shuts), monthly expirations so a 30-45 DTE window
always has a candidate, Black-Scholes quotes so implied volatility solves,
intraday lows that reach below the close (the envelope's stress pass bites),
and a few sessions whose post-close quote disagrees with the close (the
blackout has something to refuse).

It is the input of the golden runs in `tests/vela/golden/`: change nothing
here without regenerating them, and never regenerate them to make a refactor
pass.
"""

from __future__ import annotations

import datetime as dt

import numpy as np

from vela.data.market import MarketView
from vela.data.snapshot import ChainSnapshot, SpotBar
from vela.pricing.black_scholes import BlackScholes
from vela.pricing.enrich import Enricher

SYMBOL = "SYN"
RATE = 0.04
START = dt.date(2025, 1, 2)
END = dt.date(2025, 9, 30)
#: Every ninth session's 17:15 mid sits ~2% off the close (earnings-like), so
#: some decisions land on one and a blackout has orders to refuse.
DIVERGE_EVERY = 9


def sessions() -> list[dt.date]:
    day, out = START, []
    while day <= END:
        if day.weekday() < 5:
            out.append(day)
        day += dt.timedelta(days=1)
    return out


def third_fridays(year: int) -> list[dt.date]:
    out = []
    for month in range(1, 13):
        first = dt.date(year, month, 1)
        friday = first + dt.timedelta(days=(4 - first.weekday()) % 7)
        out.append(friday + dt.timedelta(days=14))
    return out


def paths(days: list[dt.date]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Close, intraday low and volatility per session, from one fixed seed."""
    rng = np.random.default_rng(20250102)
    n = len(days)
    drift = np.full(n, 0.0006)
    crash = slice(n // 2, n // 2 + 8)
    drift[crash] = -0.018  # a sell-off: puts go in the money, stops fire
    shocks = rng.normal(0.0, 0.011, n)
    close = 100.0 * np.exp(np.cumsum(drift + shocks))
    dips = np.abs(rng.normal(0.0, 0.025, n))
    dips[crash] += 0.05  # the sell-off's lows go well below its closes
    low = close * (1.0 - dips)
    t = np.arange(n)
    vol = 0.26 + 0.09 * np.sin(t / 14.0) + rng.normal(0.0, 0.01, n)
    vol[crash] += 0.15
    return close, low, np.clip(vol, 0.12, 0.70)


def chain(day: dt.date, spot: float, vol: float, expirations: list[dt.date]) -> ChainSnapshot:
    model = BlackScholes()
    exp, strike, right, bid, ask = [], [], [], [], []
    centre = 5 * round(spot / 5)
    for expiry in expirations:
        days = (expiry - day).days
        if days < 0 or days > 120:
            continue
        for k in range(int(centre) - 35, int(centre) + 40, 5):
            if k <= 0:
                continue
            for r in ("C", "P"):
                if days == 0:
                    mid = max(spot - k, 0.0) if r == "C" else max(k - spot, 0.0)
                else:
                    mid = model.price(spot, float(k), days / 365.0, RATE, vol, r)
                half = max(0.05, 0.03 * mid)
                exp.append(np.datetime64(expiry, "D"))
                strike.append(float(k))
                right.append(r)
                bid.append(round(max(mid - half, 0.0), 2))
                ask.append(round(mid + half, 2))
    return ChainSnapshot(
        date=day,
        symbol=SYMBOL,
        expiration=np.asarray(exp, dtype="datetime64[D]"),
        strike=np.asarray(strike, dtype="float64"),
        right=np.asarray(right, dtype="<U1"),
        bid=np.asarray(bid, dtype="float64"),
        ask=np.asarray(ask, dtype="float64"),
        close=np.asarray([(b + a) / 2 for b, a in zip(bid, ask, strict=True)], dtype="float64"),
        volume=np.full(len(strike), 10, dtype="int64"),
    )


def market() -> MarketView:
    days = sessions()
    close, low, vol = paths(days)
    expirations = third_fridays(2025) + third_fridays(2026)[:3]
    bars, chains = {}, {}
    for i, day in enumerate(days):
        c = round(float(close[i]), 2)
        quote = c * 1.02 if i % DIVERGE_EVERY == DIVERGE_EVERY - 1 else c
        bars[day] = SpotBar(
            date=day,
            open=c,
            high=round(c * 1.008, 2),
            low=round(float(low[i]), 2),
            close=c,
            volume=1_000_000,
            bid=round(quote - 0.01, 2),
            ask=round(quote + 0.01, 2),
        )
        # Options are struck off the 17:15 quote, as the real chain is.
        chains[day] = chain(day, quote, float(vol[i]), expirations)
    return MarketView(
        symbol=SYMBOL,
        sessions=days,
        _bars=bars,
        _chains=chains,
        _enricher=Enricher(rate=RATE),
    )

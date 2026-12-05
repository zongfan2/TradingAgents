"""Alpaca daily bars: the opt-in OHLCV fallback for an incomplete Yahoo frame.

specs/ohlcv-fallback.md. Yahoo's split-adjusted series for SNDK came back with
no prices after its 2026-11-20 8:1 split for two weeks: the frame first ran
silently on pre-split closes, then failed every run once it was 10 days
stale. Alpaca's consolidated (SIP) daily bars are an independent source the
pipeline already holds keys for.

Only plain US equity symbols are eligible. The free data plan serves SIP
history up to 15 minutes ago, so ``end`` is always at least
``SIP_DELAY`` in the past. Bars are split- and dividend-adjusted, like
yfinance's ``auto_adjust=True``.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from .errors import NoMarketDataError, VendorNotConfiguredError

#: Free-plan SIP data must end at least 15 minutes ago; one minute of margin.
SIP_DELAY = timedelta(minutes=16)

#: Bars are stamped at midnight New York time; the session date is read there.
_NEW_YORK = ZoneInfo("America/New_York")

#: A plain US listing: 1-5 letters, optionally a one- or two-letter class
#: suffix (Yahoo ``BRK-B`` is Alpaca ``BRK.B``). Exchange-suffixed symbols
#: (``0700.HK``), futures (``GC=F``), indices (``^GSPC``) and pairs are not.
_US_EQUITY = re.compile(r"[A-Z]{1,5}(?:[.-][A-Z]{1,2})?")


def alpaca_symbol(canonical: str) -> str | None:
    """The Alpaca symbol for a Yahoo canonical symbol, or None when the
    symbol is not a plain US equity Alpaca can price."""
    text = (canonical or "").strip().upper()
    if not _US_EQUITY.fullmatch(text):
        return None
    return text.replace("-", ".")


def _bars_client(api_key: str, secret: str):
    """The network seam for Alpaca market data (tests replace it)."""
    from alpaca.data.historical import StockHistoricalDataClient

    return StockHistoricalDataClient(api_key=api_key, secret_key=secret)


def _keys() -> tuple[str, str]:
    """Resolved like the execution adapter's S7 (canonical names win)."""
    api_key = os.environ.get("ALPACA_API_KEY") or os.environ.get("ALPACA_API_KEY_ID") or ""
    secret = os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("ALPACA_API_SECRET_KEY") or ""
    return api_key, secret


def fetch_daily_ohlcv(canonical: str, start: datetime, *, now: datetime | None = None) -> pd.DataFrame:
    """Daily OHLCV for ``canonical`` from ``start`` up to ``now - SIP_DELAY``.

    Returns a frame with ``Date`` (naive, the New York session date) and
    ``Open``/``High``/``Low``/``Close``/``Volume``, sorted by date. Raises
    ``NoMarketDataError`` for an ineligible symbol or no bars, and
    ``VendorNotConfiguredError`` when no Alpaca keys are set.
    """
    symbol = alpaca_symbol(canonical)
    if symbol is None:
        raise NoMarketDataError(canonical, canonical, "not a US equity symbol Alpaca can price")
    api_key, secret = _keys()
    if not api_key or not secret:
        raise VendorNotConfiguredError("Alpaca keys are not set")

    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame

    end = (now or datetime.now(timezone.utc)) - SIP_DELAY
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    request = StockBarsRequest(
        symbol_or_symbols=symbol,
        timeframe=TimeFrame.Day,
        start=start,
        end=end,
        adjustment=Adjustment.ALL,
        feed=DataFeed.SIP,
    )
    result = _bars_client(api_key, secret).get_stock_bars(request)
    data = getattr(result, "data", None) or {}
    bars = data.get(symbol) or []
    rows = [
        {
            "Date": pd.Timestamp(bar.timestamp.astimezone(_NEW_YORK).date()),
            "Open": float(bar.open),
            "High": float(bar.high),
            "Low": float(bar.low),
            "Close": float(bar.close),
            "Volume": float(bar.volume),
        }
        for bar in bars
        if bar.timestamp is not None and bar.close is not None
    ]
    if not rows:
        raise NoMarketDataError(canonical, symbol, "Alpaca returned no daily bars")
    frame = pd.DataFrame(rows).drop_duplicates(subset="Date", keep="last")
    return frame.sort_values("Date").reset_index(drop=True)

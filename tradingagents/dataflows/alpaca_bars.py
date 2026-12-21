"""Alpaca daily bars: the opt-in OHLCV fallback for an incomplete Yahoo frame.

specs/ohlcv-fallback.md. Yahoo's split-adjusted series for SNDK came back with
no prices after its 2026-11-20 8:1 split for two weeks: the frame first ran
silently on pre-split closes, then failed every run once it was 10 days
stale. Alpaca's consolidated (SIP) daily bars are an independent source the
pipeline already holds keys for.

Only plain US equity symbols are eligible. The free data plan serves SIP
history up to 15 minutes ago, so ``end`` is always at least
``SIP_DELAY`` in the past. Bars are split- and dividend-adjusted by default,
like yfinance's ``auto_adjust=True``; ``adjustment="split"`` gives split-only
bars (the daily review's benchmark read, specs/daily-review.md R2).
"""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

from .errors import NoMarketDataError, VendorNotConfiguredError

#: Free-plan SIP data must end at least 15 minutes ago; one minute of margin.
SIP_DELAY = timedelta(minutes=16)

#: One bars request may take this long, DNS and connect included. alpaca-py
#: sets no timeout of its own, so a stalled read would hold the analysis run
#: until the runner's own child timeout (2026-12-14: a read hung for minutes).
REQUEST_DEADLINE_S = 20.0
#: A timed-out, unreachable or 5xx request is tried once more after this pause.
RETRY_PAUSE_S = 2.0
_sleep = time.sleep  # test seam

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


def _within_deadline(call, seconds: float):
    """``call()`` on a daemon thread, abandoned after ``seconds`` (a stalled
    socket can then never keep the process alive or block its exit)."""
    box: dict = {}

    def run() -> None:
        try:
            box["value"] = call()
        except BaseException as exc:  # handed back to the caller's thread
            box["error"] = exc

    thread = threading.Thread(target=run, name="alpaca-bars", daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        raise TimeoutError(f"Alpaca bars request exceeded {seconds:g}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _transient(exc: BaseException) -> bool:
    """A failure worth one more try: a timeout, an unreachable host (requests'
    errors are OSErrors) or a server-side 5xx."""
    if isinstance(exc, (TimeoutError, OSError)):
        return True
    try:
        status = getattr(exc, "status_code", None)
    except Exception:
        return False
    return isinstance(status, int) and status >= 500


def _keys() -> tuple[str, str]:
    """Resolved like the execution adapter's S7 (canonical names win)."""
    api_key = os.environ.get("ALPACA_API_KEY") or os.environ.get("ALPACA_API_KEY_ID") or ""
    secret = os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("ALPACA_API_SECRET_KEY") or ""
    return api_key, secret


#: ``adjustment`` values: ``all`` (split and dividend, the fallback's own and
#: the default) or ``split`` (split only — the daily review's Yahoo basis).
ADJUSTMENTS = ("all", "split")


def fetch_daily_ohlcv(canonical: str, start: datetime, *, now: datetime | None = None,
                      adjustment: str = "all") -> pd.DataFrame:
    """Daily OHLCV for ``canonical`` from ``start`` up to ``now - SIP_DELAY``.

    Returns a frame with ``Date`` (naive, the New York session date) and
    ``Open``/``High``/``Low``/``Close``/``Volume``, sorted by date. Raises
    ``NoMarketDataError`` for an ineligible symbol or no bars, and
    ``VendorNotConfiguredError`` when no Alpaca keys are set. Each request
    has a ``REQUEST_DEADLINE_S`` deadline; a transient failure (timeout,
    unreachable host, 5xx) is retried once, anything else raises at once.
    ``adjustment`` is one of :data:`ADJUSTMENTS` (else ValueError, before
    any request).
    """
    if adjustment not in ADJUSTMENTS:
        raise ValueError(f"adjustment must be one of {ADJUSTMENTS}, not {adjustment!r}")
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
        adjustment=Adjustment.SPLIT if adjustment == "split" else Adjustment.ALL,
        feed=DataFeed.SIP,
    )
    client = _bars_client(api_key, secret)
    for attempt in (1, 2):
        try:
            result = _within_deadline(lambda: client.get_stock_bars(request), REQUEST_DEADLINE_S)
            break
        except Exception as exc:
            if attempt == 2 or not _transient(exc):
                raise
            _sleep(RETRY_PAUSE_S)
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

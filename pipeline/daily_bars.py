"""Daily bars for the pipeline's own readers: the price tape and the pool's
technical gate (specs/ohlcv-fallback.md "Pipeline readers").

Yahoo first. On 2026-12-16 and 2026-12-23 it listed the session before the run
without prices, or only a few weeks of history, for every US name: no brief
had a price tape, every gate verdict was ``fail`` and nominees were dropped.
With the analysis loader's opt-in fallback on, a US listing whose Yahoo bars
have a gap is read again from Alpaca's consolidated bars. Both are adjusted
for splits only; one source serves the whole series, they are never mixed.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time as _time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from pipeline.common import locked_append, market_calendar, to_utc_iso

logger = logging.getLogger("pipeline.daily_bars")

#: The analysis loader's switch and event log (specs/ohlcv-fallback.md).
FALLBACK_ENV = "TRADINGAGENTS_OHLCV_FALLBACK"
LOG_ENV = "TRADINGAGENTS_OHLCV_FALLBACK_LOG"

#: A New York session's bar is final at this local time.
_FINAL_AT = time(16, 30)
_NEW_YORK = ZoneInfo("America/New_York")
#: The newest regular sessions a US series must list. An older one it omits is
#: no gap: vendors lag at the end, and the calendar does not know a one-off
#: closure, which would otherwise ask for a second read for months.
RECENT_SESSIONS = 5
#: Rows from the end in which an unpriced row is a gap where no other source
#: can be asked: the gate's volume window.
UNPRICED_WINDOW = 20
#: Failed Alpaca reads in a row after which this process stops asking: each
#: can take two request deadlines, and a run reads up to thirty names.
MAX_FAILURES = 2
#: Seconds of Alpaca reads after which it stops too (the last read may still
#: overrun by its two deadlines): the pool builder has 180 s for its gate.
READ_BUDGET_S = 90.0
#: Days of history per yfinance ``period`` used here.
_PERIOD_DAYS = {"2mo": 62, "2y": 731}
#: Two adjustments of one close differ by more than this only across a split
#: (the smallest are 1 for 100). The prices carry four decimals, and the two
#: sources' closes of a session were at most 0.3 % apart (26 names, 100 days).
_SPLIT_STEP = 0.005

Bar = tuple[date, float, float, float, float, float]  # session date, open, high, low, close, volume


@dataclass(frozen=True)
class DailyBars:
    #: By date, as listed: a price the source does not have is NaN.
    rows: tuple[Bar, ...] = ()
    #: Ex-dates of the splits in the history.
    splits: tuple[date, ...] = ()
    #: Why the series is not complete up to the last finished session, None
    #: when it is (one source alone can only tell that it has no rows, or a
    #: recent one without a price).
    gap: str | None = None


def priced(bar: Bar) -> bool:
    return math.isfinite(bar[4]) and bar[4] > 0 and math.isfinite(bar[5])


def fallback_on() -> bool:
    """Whether a US listing's gap may be read from Alpaca."""
    return os.environ.get(FALLBACK_ENV, "").strip().lower() == "alpaca"


def last_final_session(now: datetime) -> date:
    """The newest regular NYSE session whose bar is final at ``now``."""
    local = now.astimezone(_NEW_YORK)
    day = local.date() if local.time() >= _FINAL_AT else local.date() - timedelta(days=1)
    return market_calendar().last_nyse_session(day)


def _history(ticker: str, period: str):
    """The network seam for Yahoo (tests replace it): the yfinance history,
    adjusted for splits, not for dividends."""
    import yfinance as yf  # deferred: pipeline components stay import-light

    return yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=False)


def yahoo(ticker: str, period: str) -> DailyBars:
    """The ticker's bars as Yahoo lists them."""
    rows, splits = [], []
    for index, row in _history(ticker, period).iterrows():
        moment = index.to_pydatetime() if hasattr(index, "to_pydatetime") else index
        day = moment.date() if isinstance(moment, datetime) else moment
        rows.append((day, *(float(row[name]) for name in ("Open", "High", "Low", "Close", "Volume"))))
        ratio = float(row.get("Stock Splits", 0.0))
        if ratio == ratio and ratio not in (0.0, 1.0):
            splits.append(day)
    return DailyBars(tuple(sorted(rows, key=lambda bar: bar[0])), tuple(sorted(splits)))


def alpaca(ticker: str, period: str, now: datetime, *, with_splits: bool) -> DailyBars:
    """Alpaca's consolidated bars on Yahoo's basis (split-adjusted only).
    ``with_splits`` reads the unadjusted closes too and dates the splits from
    the two, whatever Yahoo knows of them."""
    from tradingagents.dataflows import alpaca_bars

    start = now - timedelta(days=_PERIOD_DAYS[period])

    def read(adjustment: str) -> list[Bar]:
        frame = alpaca_bars.fetch_daily_ohlcv(ticker, start, now=now, adjustment=adjustment)
        columns = (frame[name] for name in ("Date", "Open", "High", "Low", "Close", "Volume"))
        return [(stamp.date(), *map(float, values)) for stamp, *values in zip(*columns, strict=True)]

    rows = read("split")
    return DailyBars(tuple(rows), _split_dates(rows, read("raw")) if with_splits else ())


def _split_dates(adjusted: list[Bar], raw: list[Bar]) -> tuple[date, ...]:
    """The days from which an unadjusted close stands on a new scale; the day
    after the last bar when that one is rescaled too (a split no session has
    traded on yet, before the open of its ex-date)."""
    unadjusted = {bar[0]: bar[4] for bar in raw}
    scale = [(bar[0], unadjusted[bar[0]] / bar[4]) for bar in adjusted if bar[0] in unadjusted and priced(bar)]
    if not scale:
        return ()
    scale.append((scale[-1][0] + timedelta(days=1), 1.0))
    return tuple(day for (_before, old), (day, new) in zip(scale, scale[1:], strict=False)
                 if abs(new / old - 1) > _SPLIT_STEP)


def _unpriced(rows: tuple[Bar, ...], window: int) -> str | None:
    if not rows:
        return "no rows"
    days = [bar[0].isoformat() for bar in rows[-window:] if not priced(bar)]
    return f"no prices for {', '.join(days[:3])}{' …' if len(days) > 3 else ''}" if days else None


def _incomplete(rows: tuple[Bar, ...], window: list[date]) -> str | None:
    """Why a US listing's rows call for a second source; None when they do
    not. ``window``: the regular sessions the caller needs, newest first."""
    listed = {bar[0] for bar in rows}
    for day in window[:RECENT_SESSIONS]:
        if rows and day not in listed and day > rows[0][0]:
            return f"no row for {day}"
    if 0 < len(rows) < len(window):  # a truncated history, or a recent listing
        return f"only {len(rows)} of {len(window)} sessions"
    return _unpriced(rows, len(window))


def _closes(bars: DailyBars, since: date) -> dict[date, float]:
    return {bar[0]: bar[4] for bar in bars.rows if bar[0] >= since and priced(bar)}


def same_scale(ours: Mapping[date, float], theirs: Mapping[date, float]) -> bool:
    """Whether two sources adjust a ticker's closes alike, as far as the
    sessions both price can tell. A split one has not adjusted for yet, or a
    spin-off (Yahoo adjusts for it, Alpaca does not), moves every close before
    it, so the oldest one shows it."""
    both = ours.keys() & theirs.keys()
    return not both or abs(ours[min(both)] / theirs[min(both)] - 1) <= _SPLIT_STEP


_LOCK = threading.Lock()
_failures = 0  # Alpaca reads that failed in a row
_spent = 0.0  # seconds of Alpaca reads
_monotonic = _time.monotonic  # test seam
_logged: set[tuple[str, str, str]] = set()


def read(ticker: str, period: str, sessions: int, *, with_splits: bool = False,
         now: datetime | None = None) -> DailyBars:
    """``ticker``'s daily bars, split-adjusted: Yahoo's, or Alpaca's when a US
    listing's Yahoo bars are incomplete and Alpaca prices more. ``sessions``
    is how many the caller needs. A US series ends at its last finished
    session. Raises Yahoo's error when nothing could be read; a series that
    may be incomplete says so in ``gap``."""
    now = now or datetime.now(timezone.utc)
    error: Exception | None = None
    try:
        first = yahoo(ticker, period)
    except Exception as exc:
        first, error = DailyBars(), exc
    if not market_calendar().is_us_listing(ticker):
        if error is not None:
            raise error
        return replace(first, gap=_unpriced(first.rows, UNPRICED_WINDOW))
    window = [last_final_session(now)]
    while len(window) < sessions:
        window.append(market_calendar().last_nyse_session(window[-1] - timedelta(days=1)))
    first = replace(first, rows=tuple(bar for bar in first.rows if bar[0] <= window[0]))
    reason = type(error).__name__ if error is not None else _incomplete(first.rows, window)
    if reason is None:
        return first
    if not fallback_on():
        if error is not None:
            raise error
        return replace(first, gap=_unpriced(first.rows, UNPRICED_WINDOW))
    second = _second_read(ticker, period, now, reason, with_splits)
    if second is None:
        if error is not None:
            raise error
        return replace(first, gap=reason)
    second = replace(second, rows=tuple(bar for bar in second.rows if bar[0] <= window[0]))
    ours, theirs = _closes(first, window[-1]), _closes(second, window[-1])
    # Those either source knows, whichever serves: it may not be adjusted for one yet.
    splits = tuple(sorted({*first.splits, *second.splits}))
    if not same_scale(ours, theirs):
        logger.warning("daily bars for %s from Yahoo are incomplete (%s); Alpaca's are adjusted differently",
                       ticker, reason)
        _log_event(ticker, now, "failed", reason, detail="ScaleMismatch: the sources adjust the closes differently")
        return replace(first, splits=splits, gap=reason)
    # The newer end wins, then the fuller window; a tie keeps Yahoo's.
    better = (max(theirs, default=date.min), len(theirs)) > (max(ours, default=date.min), len(ours))
    # Both answered: an older session neither prices did not trade. The last
    # finished one, or one only the source not served prices, is a hole.
    lacks = sorted({window[0], *ours, *theirs} - (theirs if better else ours).keys())
    gap = f"no prices for {lacks[-1]}" if lacks else None
    # "served" tells the daily review the hole is filled.
    _log_event(ticker, now, "not-newer" if not better else "failed" if gap else "served", reason,
               through=max(theirs, default=None), detail=f"StillIncomplete: {gap}" if better and gap else None)
    if error is not None and not better:
        raise error
    return replace(second if better else first, splits=splits, gap=gap)


def _second_read(ticker: str, period: str, now: datetime, reason: str, with_splits: bool) -> DailyBars | None:
    """Alpaca's bars; None when the read failed (logged), or was not tried:
    :data:`MAX_FAILURES` failed in a row, or :data:`READ_BUDGET_S` is spent."""
    global _failures, _spent
    with _LOCK:
        gave_up = ("the reads before it failed" if _failures >= MAX_FAILURES
                   else "the time budget is spent" if _spent >= READ_BUDGET_S else None)
    started = _monotonic()
    try:
        if gave_up:
            raise RuntimeError(f"not asked: {gave_up}")
        bars = alpaca(ticker, period, now, with_splits=with_splits)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {' '.join(str(exc).split())}"[:200]
        logger.warning("daily bars for %s from Yahoo are incomplete (%s); Alpaca failed (%s)", ticker, reason,
                       type(exc).__name__)
        _log_event(ticker, now, "failed", reason, detail=detail)
        # A symbol Alpaca has no bars for, or does not know, says nothing about the next one.
        if not gave_up and type(exc).__name__ != "NoMarketDataError":
            with _LOCK:
                _failures += 1
        return None
    finally:
        with _LOCK:
            _spent += _monotonic() - started
    with _LOCK:
        _failures = 0
    return bars


def _log_event(ticker: str, now: datetime, outcome: str, reason: str, *, through: date | None = None,
               detail: str | None = None) -> None:
    """One line per (symbol, New York date, outcome) per process in the
    analysis loader's event log, which the daily review reads. Never raises."""
    if outcome == "served":
        logger.warning("daily bars for %s from Alpaca through %s (Yahoo: %s)", ticker, through, reason)
    path = os.environ.get(LOG_ENV, "").strip()
    day = now.astimezone(_NEW_YORK).date().isoformat()
    with _LOCK:
        if not path or (ticker, day, outcome) in _logged:
            return
        _logged.add((ticker, day, outcome))
    try:
        locked_append(Path(path).expanduser(), json.dumps(
            {"ts": to_utc_iso(datetime.now(timezone.utc)), "symbol": ticker, "date": day, "outcome": outcome,
             "reason": reason, "through": through.isoformat() if through else None, "detail": detail,
             "pid": os.getpid()}, ensure_ascii=False))
    except Exception as exc:
        logger.warning("fallback event not logged (%s)", type(exc).__name__)

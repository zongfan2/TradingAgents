import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated, NamedTuple

import numpy as np
import pandas as pd
import yfinance as yf
from stockstats import wrap
from yfinance.exceptions import YFRateLimitError

from .config import get_config
from .market_calendar import holidays, last_session
from .symbol_utils import NoMarketDataError, normalize_symbol, session_for_ticker
from .utils import safe_ticker_component

logger = logging.getLogger(__name__)

# A vendor's latest OHLCV row more than this many calendar days before the
# requested date is treated as stale, unless the exchange has not traded since
# (Lunar New Year). Generous enough to span long holiday weekends, tight enough
# to catch the year-old frames yfinance occasionally returns (#1021).
MAX_OHLCV_STALE_DAYS = 10

# How long a same-day cache that does not yet reach the requested day may be
# reused before it is refetched (#1150). Short enough that an intraday run picks
# up today's close soon after it publishes, long enough that a day with no bar
# at all (weekend, holiday) cannot trigger a download on every call.
OHLCV_CACHE_TTL_SECONDS = 900

# Where an exchange's holidays are not known, a frame whose newest priced row is
# this many weekdays or more before the requested date is incomplete
# (specs/ohlcv-fallback.md): a normal pre-market run misses 0 weekdays, a
# one-day market holiday 1.
INCOMPLETE_MIN_MISSING_WEEKDAYS = 2

# An adjusted High or Low may miss its own Open or Close by float rounding
# (price × adjustment ratio); beyond this relative gap the bar is impossible.
PRICE_ROUNDING = 1e-6

# The only OHLCV fallback source (config ``ohlcv_fallback``); anything else
# — the default "off" included — keeps the Yahoo-only behavior.
OHLCV_FALLBACK_ALPACA = "alpaca"


def yf_retry(func, max_retries=3, base_delay=2.0):
    """Execute a yfinance call with exponential backoff on rate limits.

    yfinance raises YFRateLimitError on HTTP 429 responses but does not
    retry them internally. This wrapper adds retry logic specifically
    for rate limits. Other exceptions propagate immediately.
    """
    for attempt in range(max_retries + 1):
        try:
            return func()
        except YFRateLimitError:
            if attempt < max_retries:
                delay = base_delay * (2 ** attempt)
                logger.warning(f"Yahoo Finance rate limited, retrying in {delay:.0f}s (attempt {attempt + 1}/{max_retries})")
                time.sleep(delay)
            else:
                raise


def _ensure_date_column(data: pd.DataFrame) -> pd.DataFrame:
    """Normalize the date column to ``Date``.

    Some yfinance builds leave the index unnamed (so ``reset_index()`` yields
    ``index``) or use ``Datetime`` for intraday data. Rename the first
    date-like column so indicators don't silently drop when it isn't ``Date``.
    """
    if "Date" in data.columns:
        return data
    for candidate in ("index", "Datetime", "date"):
        if candidate in data.columns:
            return data.rename(columns={candidate: "Date"})
    return data


def _clean_dataframe(data: pd.DataFrame) -> pd.DataFrame:
    """Normalize a stock DataFrame for stockstats: parse dates, drop invalid rows, fill price gaps."""
    data = _ensure_date_column(data)
    data["Date"] = pd.to_datetime(data["Date"], errors="coerce")
    data = data.dropna(subset=["Date"])

    price_cols = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in data.columns]
    data[price_cols] = data[price_cols].apply(pd.to_numeric, errors="coerce")
    data = data.dropna(subset=["Close"])
    data[price_cols] = data[price_cols].ffill().bfill()

    return data


def _coerce_ohlcv_dates(data: pd.DataFrame) -> pd.Series:
    """Return parsed dates from an OHLCV frame, whether Date is a column or the index."""
    if "Date" in data.columns:
        return pd.to_datetime(data["Date"], errors="coerce").dropna()
    # yfinance keeps the dates in the index (a DatetimeIndex, sometimes unnamed).
    if isinstance(data.index, pd.DatetimeIndex):
        return pd.Series(pd.to_datetime(data.index, errors="coerce")).dropna()
    # Fallback: expose the index and look for any date-like column.
    df = data.reset_index()
    for col in ("Date", "Datetime", "date", "index"):
        if col in df.columns:
            parsed = pd.to_datetime(df[col], errors="coerce").dropna()
            if not parsed.empty:
                return parsed
    return pd.Series(dtype="datetime64[ns]")


def _assert_ohlcv_not_stale(
    data: pd.DataFrame,
    curr_date: str,
    symbol: str,
    canonical: str | None = None,
    *,
    max_stale_days: int = MAX_OHLCV_STALE_DAYS,
) -> None:
    """Reject OHLCV whose latest row is far older than curr_date and not of the
    exchange's last session before it.

    Raises NoMarketDataError (with a stale-specific detail) so the router treats
    it like any other "no usable data from this vendor" — try the next vendor,
    then emit one clear unavailable signal. Empty frames are left to the
    caller's existing no-data handling; this guards only the dangerous case of
    present-but-stale rows (a vendor returning a year-old frame that would
    otherwise feed wrong prices to the agent, #1021).
    """
    if data is None or data.empty:
        return
    requested = pd.to_datetime(curr_date, errors="coerce")
    if pd.isna(requested):
        return
    requested = requested.normalize()
    dates = _coerce_ohlcv_dates(data)
    if dates.empty:
        return
    latest = dates.max().normalize()
    stale_days = (requested - latest).days
    last = last_session(canonical or symbol, requested.date() - timedelta(days=1))
    if stale_days > max_stale_days and latest.date() < last:
        raise NoMarketDataError(
            symbol,
            canonical,
            f"latest row is {latest.date()}, {stale_days} days before the "
            f"requested {requested.date()} (stale) — refusing to use it",
        )


def _needs_same_day_refresh(data_file, curr_date_dt, today_date) -> bool:
    """Whether a cached frame must be refetched to reflect the requested day.

    The cache file is keyed per day, so without this a run started before the
    day's bar was final keeps serving that snapshot to every later run (#1150).
    Two distinct staleness cases exist for a current-day request: the bar may be
    missing entirely, or present but still in progress — Yahoo publishes a
    partial daily candle during market hours, whose ``Close`` is not the closing
    price. Row inspection cannot tell a partial bar from a final one, so the TTL
    governs every current-day cache. Historical requests always reuse the cache,
    since those rows are immutable.
    """
    if curr_date_dt.date() < today_date.date():
        return False
    return time.time() - os.path.getmtime(data_file) > OHLCV_CACHE_TTL_SECONDS


def _cache_file_usable(path: str, final_at: datetime | None) -> bool:
    """Whether the day file exists and, when ``final_at`` is given (the plan
    validator only), was written at or after it: neither the host's date nor
    the TTL shows that a cached bar was final when it was read.

    Ask before reading the rows: a file rewritten in between then looks older
    than its rows, never newer.
    """
    try:
        written = os.path.getmtime(path)
    except OSError:
        return False
    return final_at is None or written >= final_at.timestamp()


def priceless_tail(raw: pd.DataFrame, curr_date_dt: pd.Timestamp) -> list[pd.Timestamp]:
    """Dates up to ``curr_date_dt`` listed after the newest priced row but
    without a Close: the session is in the frame, its prices are not.

    Read from the frame as delivered, before ``_clean_dataframe`` drops those
    rows (SNDK after its 2026-11-20 split: a 11-20 row with volume and no
    prices, so the frame silently ended at 11-19).
    """
    frame = _ensure_date_column(raw.reset_index() if "Date" not in raw.columns else raw)
    if "Date" not in frame.columns or "Close" not in frame.columns:
        return []
    dates = pd.to_datetime(frame["Date"], errors="coerce")
    if getattr(dates.dt, "tz", None) is not None:
        dates = dates.dt.tz_localize(None)
    closes = pd.to_numeric(frame["Close"], errors="coerce")
    keep = dates.notna() & (dates.dt.normalize() <= curr_date_dt.normalize())
    dates, closes = dates[keep].dt.normalize(), closes[keep]
    priced = dates[closes.notna()]
    missing = dates[closes.isna()]
    if not priced.empty:
        missing = missing[missing > priced.max()]
    return sorted(set(missing))


def unusable_bars(raw: pd.DataFrame, curr_date_dt: pd.Timestamp) -> list[pd.Timestamp]:
    """Dates up to ``curr_date_dt`` listed without four usable prices: an
    Open, High, Low or Close that is missing, not finite or not positive, or a
    High/Low inside the bar's other prices.

    Read from the frame as delivered, like :func:`priceless_tail`:
    ``_clean_dataframe`` fills a missing range price from a neighbouring
    session and drops a row without a Close, so afterwards neither shows.
    """
    frame = _ensure_date_column(raw.reset_index() if "Date" not in raw.columns else raw)
    if "Date" not in frame.columns:
        return []
    dates = pd.to_datetime(frame["Date"], errors="coerce")
    if getattr(dates.dt, "tz", None) is not None:
        dates = dates.dt.tz_localize(None)
    prices = frame.reindex(columns=["Open", "High", "Low", "Close"]).apply(pd.to_numeric, errors="coerce").astype(float)
    usable = (np.isfinite(prices) & (prices > 0)).all(axis=1)
    slack = 1 + PRICE_ROUNDING
    possible = (prices["High"] * slack >= prices[["Open", "Low", "Close"]].max(axis=1)) & (
        prices["Low"] <= prices[["Open", "Close"]].min(axis=1) * slack
    )
    keep = ~(usable & possible) & dates.notna() & (dates.dt.normalize() <= curr_date_dt.normalize())
    return sorted(set(dates[keep].dt.normalize()))


def incomplete_reason(
    priced: pd.DataFrame, tail: list[pd.Timestamp], curr_date_dt: pd.Timestamp, canonical: str
) -> str | None:
    """Why a priced frame of ``canonical`` (``Date`` column, rows on or before
    the requested date) cannot be trusted to reach ``curr_date_dt``; None when
    it can. It must reach its exchange's last regular session before that date;
    where the holidays are not known, one missing weekday passes."""
    if tail:
        shown = ", ".join(day.strftime("%Y-%m-%d") for day in tail[:3])
        return f"no prices for {shown}{' …' if len(tail) > 3 else ''}"
    if priced is None or priced.empty or "Date" not in priced.columns:
        return "no priced rows"
    newest = pd.to_datetime(priced["Date"]).max().normalize()
    before = curr_date_dt.date() - timedelta(days=1)
    if holidays(canonical, before.year) is not None:
        expected = last_session(canonical, before)
        if newest.date() < expected:
            return f"newest priced row is {newest.date()}, expected {expected}"
        return None
    missing = int(np.busday_count(
        (newest + pd.Timedelta(days=1)).date(), curr_date_dt.normalize().date()
    ))
    if missing >= INCOMPLETE_MIN_MISSING_WEEKDAYS:
        return f"newest priced row {newest.date()} is {missing} weekdays before {curr_date_dt.date()}"
    return None


def ohlcv_fallback_enabled() -> bool:
    """Whether the opt-in OHLCV fallback is configured (specs/ohlcv-fallback.md)."""
    return str(get_config().get("ohlcv_fallback") or "off").strip().lower() == OHLCV_FALLBACK_ALPACA


#: Per process (one analysis run is one process): fallback cache file -> the
#: detail of its failed Alpaca read, so the run's many indicator calls do not
#: each wait out the same failing request again.
_FAILED_FETCHES: dict[str, str] = {}
#: Per process: (symbol, date, outcome) already written to the event log.
_LOGGED_EVENTS: set[tuple[str, str, str]] = set()
_EVENT_LOCK = threading.Lock()


def _log_fallback_event(
    canonical: str,
    curr_date: str,
    outcome: str,
    reason: str,
    *,
    through: pd.Timestamp | None = None,
    detail: str | None = None,
) -> None:
    """One JSON line per (symbol, requested date, outcome) per process to the
    config ``ohlcv_fallback_log`` file (specs/ohlcv-fallback.md "Event log").
    No path configured: nothing is written. Never raises."""
    try:
        path = os.path.expanduser(str(get_config().get("ohlcv_fallback_log") or "").strip())
        if not path:
            return
        day = pd.to_datetime(curr_date).date().isoformat()
        key = (canonical, day, outcome)
        with _EVENT_LOCK:
            if key in _LOGGED_EVENTS:
                return
            _LOGGED_EVENTS.add(key)
        line = json.dumps(
            {
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "symbol": canonical,
                "date": day,
                "outcome": outcome,
                "reason": reason,
                "through": None if through is None else pd.Timestamp(through).date().isoformat(),
                "detail": detail,
                "pid": os.getpid(),
            },
            ensure_ascii=False,
        )
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception as exc:
        logger.warning("OHLCV fallback event not logged (%s)", type(exc).__name__)


def _fallback_ohlcv(
    symbol: str,
    canonical: str,
    curr_date: str,
    *,
    cache_file: str,
    start_date: pd.Timestamp,
    today_date: pd.Timestamp,
    yahoo_newest: pd.Timestamp | None,
    reason: str,
    log_date: str | None = None,
    final_at: datetime | None = None,
) -> tuple[pd.DataFrame, list[pd.Timestamp]] | None:
    """Alpaca daily bars for an incomplete Yahoo frame (specs/ohlcv-fallback.md),
    with the :func:`unusable_bars` of Alpaca's own rows.

    None — the caller keeps its Yahoo-only behavior — when the fallback is
    off, the symbol is not a US equity, the fetch fails, or the bars are not
    newer than Yahoo's newest priced row. Never raises. ``log_date`` is the
    event log's requested date when it is not ``curr_date``; ``final_at`` as
    in :func:`_cache_file_usable`.
    """
    log_date = log_date or curr_date
    if not ohlcv_fallback_enabled():
        logger.warning("OHLCV for %s from Yahoo is incomplete (%s); no fallback configured", canonical, reason)
        _log_fallback_event(canonical, log_date, "off", reason)
        return None
    from .alpaca_bars import alpaca_symbol, fetch_daily_ohlcv

    if alpaca_symbol(canonical) is None:
        logger.info("OHLCV for %s from Yahoo is incomplete (%s); Alpaca cannot price it", canonical, reason)
        _log_fallback_event(canonical, log_date, "ineligible", reason)
        return None
    curr_date_dt = pd.to_datetime(curr_date)
    try:
        frame = None
        if _cache_file_usable(cache_file, final_at) and not _needs_same_day_refresh(
            cache_file, curr_date_dt, today_date
        ):
            cached = pd.read_csv(cache_file, on_bad_lines="skip", encoding="utf-8")
            if not cached.empty and "Close" in cached.columns:
                frame = cached
        if frame is None:
            with _EVENT_LOCK:
                failed_before = _FAILED_FETCHES.get(cache_file)
            if failed_before is not None:
                # This run's earlier read failed: not waited out again, but
                # still one line for this requested date.
                _log_fallback_event(canonical, log_date, "failed", reason, detail=failed_before)
                return None
            fetched = fetch_daily_ohlcv(canonical, start_date.to_pydatetime())
            fetched.to_csv(cache_file, index=False, encoding="utf-8")
            frame = fetched
        unusable = unusable_bars(frame, curr_date_dt)
        frame = _clean_dataframe(frame)
        frame = frame[frame["Date"] <= curr_date_dt]
        if frame.empty:
            raise NoMarketDataError(symbol, canonical, "no Alpaca bars on or before the requested date")
        _assert_ohlcv_not_stale(frame, curr_date, symbol, canonical)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {' '.join(str(exc).split())}"[:200]
        logger.warning("OHLCV fallback for %s failed (%s); keeping Yahoo (%s)", canonical, detail, reason)
        with _EVENT_LOCK:
            _FAILED_FETCHES[cache_file] = detail
        _log_fallback_event(canonical, log_date, "failed", reason, detail=detail)
        return None
    newest = frame["Date"].max()
    if yahoo_newest is not None and newest <= yahoo_newest:
        logger.warning(
            "OHLCV fallback for %s is not newer than Yahoo (%s); keeping Yahoo (%s)",
            canonical, newest.date(), reason,
        )
        _log_fallback_event(canonical, log_date, "not-newer", reason, through=newest)
        return None
    logger.warning("OHLCV for %s from Alpaca daily bars through %s (Yahoo: %s)", canonical, newest.date(), reason)
    _log_fallback_event(canonical, log_date, "served", reason, through=newest)
    return frame, unusable


class _LoadedOhlcv(NamedTuple):
    """A served frame, its source, and the :func:`unusable_bars` of that
    source's rows (never of the other's)."""

    frame: pd.DataFrame
    source: str
    unusable: list[pd.Timestamp]


def load_ohlcv(symbol: str, curr_date: str) -> pd.DataFrame:
    """Fetch OHLCV data with caching, filtered to prevent look-ahead bias.

    Downloads 5 years of data up to today and caches per symbol. On
    subsequent calls the cache is reused. Rows after curr_date are
    filtered out so backtests never see future prices.
    """
    return load_ohlcv_with_source(symbol, curr_date)[0]


def load_ohlcv_with_source(symbol: str, curr_date: str) -> tuple[pd.DataFrame, str]:
    """``load_ohlcv`` plus where its rows came from: ``"yahoo"``, or
    ``"alpaca"`` when the Yahoo frame was incomplete and the opt-in fallback
    served newer rows (specs/ohlcv-fallback.md)."""
    loaded = _load_ohlcv(symbol, curr_date)
    return loaded.frame, loaded.source


def load_finished_ohlcv(
    symbol: str, requested_date: str, last_day: str, bars: int, *, final_at: datetime
) -> pd.DataFrame:
    """The last ``bars`` daily bars up to ``last_day``, the latest day whose
    session has finished, for a deterministic price check of a plan written on
    ``requested_date`` (specs/ohlcv-fallback.md "Plan validator").

    The same loader, adjustment, caches and fallback rules as ``load_ohlcv``,
    but the source too is chosen on the rows up to ``last_day``: a partial or
    priceless later bar never moves the check to another vendor, so the
    analysis may have been served a different one. Unlike ``load_ohlcv``,
    never serves a frame that stops before the last finished session, a
    window with a listed but unusable bar in it, or fewer than ``bars`` bars:
    raises NoMarketDataError instead. ``final_at`` (timezone-aware) is when the
    newest of those bars became final: a cache file written before it is
    fetched again.
    """
    canonical = normalize_symbol(symbol)
    day = pd.to_datetime(last_day).normalize()
    # The fallback triggers judge the rows for the day after ``last_day``, as in
    # a pre-market graph run, but see no row of that day: the graph's read
    # does, and can take the other source.
    loaded = _load_ohlcv(
        symbol, last_day, due=day + pd.Timedelta(days=1), log_date=requested_date, final_at=final_at
    )
    frame = loaded.frame.sort_values("Date").drop_duplicates(subset="Date", keep="last")
    if frame.empty:
        raise NoMarketDataError(symbol, canonical, f"no priced rows on or before {last_day}")
    # The price tape's rule: the newest bar must be its exchange's last regular
    # session's (the last weekday's where the holidays are not known), so a
    # one-off closure fails like a missing session. CN/HK close for whole weeks:
    # in a year without their holidays the 10-day stale guard has to do.
    newest, expected = frame["Date"].iloc[-1].date(), last_session(canonical, day.date())
    exempt = session_for_ticker(canonical) == "cn" and holidays(canonical, day.year) is None
    if newest < expected and not exempt:
        raise NoMarketDataError(
            symbol, canonical, f"newest finished bar is {newest}, expected {expected} (a missing session)"
        )
    if len(frame) < bars:
        raise NoMarketDataError(symbol, canonical, f"only {len(frame)} of {bars} finished daily bars")
    window = frame.tail(bars).reset_index(drop=True)
    holes = [hole for hole in loaded.unusable if hole >= window["Date"].iloc[0].normalize()]
    if holes:
        raise NoMarketDataError(
            symbol, canonical, f"no usable Open, High, Low and Close for {holes[-1].date()} ({loaded.source})"
        )
    return window


def _load_ohlcv(
    symbol: str,
    curr_date: str,
    *,
    due: pd.Timestamp | None = None,
    log_date: str | None = None,
    final_at: datetime | None = None,
) -> _LoadedOhlcv:
    """The one OHLCV read behind both loaders above. ``due`` is the date the
    completeness rule judges the rows for, ``log_date`` the event log's
    requested date; both default to ``curr_date``. A cache file of either
    source written before ``final_at`` is not served; None (the graph) sets
    no such limit."""
    # Resolve broker/forex symbols (XAUUSD+ -> GC=F) to Yahoo's convention,
    # then reject values that would escape the cache directory when
    # interpolated into the cache filename (e.g. ``../../tmp/x``).
    canonical = normalize_symbol(symbol)
    safe_symbol = safe_ticker_component(canonical)

    config = get_config()
    curr_date_dt = pd.to_datetime(curr_date)

    # Cache uses a fixed window (5y to today) so one file per symbol.
    today_date = pd.Timestamp.today()
    start_date = today_date - pd.DateOffset(years=5)
    start_str = start_date.strftime("%Y-%m-%d")
    # yfinance ``end`` is EXCLUSIVE; request tomorrow so today's row is included
    # when curr_date is the current day (#986). Look-ahead is still prevented by
    # the curr_date filter below.
    end_str = (today_date + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

    os.makedirs(config["data_cache_dir"], exist_ok=True)
    data_file = os.path.join(
        config["data_cache_dir"],
        f"{safe_symbol}-YFin-data-{start_str}-{end_str}.csv",
    )
    # Same day-keyed window as the Yahoo cache, so it expires the same way.
    fallback_file = os.path.join(
        config["data_cache_dir"],
        f"{safe_symbol}-Alpaca-data-{start_str}-{end_str}.csv",
    )

    # A cached file may be empty if a prior fetch failed (unknown symbol,
    # transient rate limit). Treat an empty/columnless cache as a miss and
    # re-fetch rather than serving the poisoned file forever.
    data = None
    if _cache_file_usable(data_file, final_at):
        cached = pd.read_csv(data_file, on_bad_lines="skip", encoding="utf-8")
        # Serve the cache only when it is usable and not a stale snapshot of the
        # day being requested (#1150); otherwise fall through and refetch.
        if (
            not cached.empty
            and "Close" in cached.columns
            and not _needs_same_day_refresh(data_file, curr_date_dt, today_date)
        ):
            data = cached

    if data is None:
        downloaded = yf_retry(lambda: yf.download(
            canonical,
            start=start_str,
            end=end_str,
            multi_level_index=False,
            progress=False,
            auto_adjust=True,
        ))
        downloaded = _ensure_date_column(downloaded.reset_index())
        # Only cache real data — never persist an empty frame.
        if downloaded.empty or "Close" not in downloaded.columns:
            fallback = _fallback_ohlcv(
                symbol, canonical, curr_date, cache_file=fallback_file, start_date=start_date,
                today_date=today_date, yahoo_newest=None, reason="Yahoo Finance returned no rows",
                log_date=log_date, final_at=final_at,
            )
            if fallback is not None:
                return _LoadedOhlcv(fallback[0], OHLCV_FALLBACK_ALPACA, fallback[1])
            raise NoMarketDataError(
                symbol, canonical, "Yahoo Finance returned no rows"
            )
        downloaded.to_csv(data_file, index=False, encoding="utf-8")
        data = downloaded

    tail = priceless_tail(data, curr_date_dt)
    unusable = unusable_bars(data, curr_date_dt)
    data = _clean_dataframe(data)

    # Filter to curr_date to prevent look-ahead bias in backtesting
    data = data[data["Date"] <= curr_date_dt]

    reason = incomplete_reason(data, tail, curr_date_dt if due is None else due, canonical)
    if reason is not None:
        fallback = _fallback_ohlcv(
            symbol,
            canonical,
            curr_date,
            cache_file=fallback_file,
            start_date=start_date,
            today_date=today_date,
            yahoo_newest=None if data.empty else data["Date"].max(),
            reason=reason,
            log_date=log_date,
            final_at=final_at,
        )
        if fallback is not None:
            return _LoadedOhlcv(fallback[0], OHLCV_FALLBACK_ALPACA, fallback[1])

    # Reject a stale frame (latest row far older than curr_date) rather than
    # feeding year-old prices into indicators (#1021).
    _assert_ohlcv_not_stale(data, curr_date, symbol, canonical)

    return _LoadedOhlcv(data, "yahoo", unusable)


def filter_financials_by_date(data: pd.DataFrame, curr_date: str) -> pd.DataFrame:
    """Drop financial statement columns (fiscal period timestamps) after curr_date.

    yfinance financial statements use fiscal period end dates as columns.
    Columns after curr_date represent future data and are removed to
    prevent look-ahead bias.
    """
    if not curr_date or data.empty:
        return data
    cutoff = pd.Timestamp(curr_date)
    mask = pd.to_datetime(data.columns, errors="coerce") <= cutoff
    return data.loc[:, mask]


class StockstatsUtils:
    @staticmethod
    def get_stock_stats(
        symbol: Annotated[str, "ticker symbol for the company"],
        indicator: Annotated[
            str, "quantitative indicators based off of the stock data for the company"
        ],
        curr_date: Annotated[
            str, "curr date for retrieving stock price data, YYYY-mm-dd"
        ],
    ):
        data = load_ohlcv(symbol, curr_date)
        df = wrap(data)
        df["Date"] = df["Date"].dt.strftime("%Y-%m-%d")
        curr_date_str = pd.to_datetime(curr_date).strftime("%Y-%m-%d")

        df[indicator]  # trigger stockstats to calculate the indicator
        matching_rows = df[df["Date"].str.startswith(curr_date_str)]

        if not matching_rows.empty:
            indicator_value = matching_rows[indicator].values[0]
            return indicator_value
        else:
            return "N/A: Not a trading day (weekend or holiday)"

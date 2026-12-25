"""Daily post-close review and data archive (specs/daily-review.md).

After the US close the day's research, decisions, orders and market moves
are archived by category and date under ``TRADINGAGENTS_ARCHIVE_DIR``
(default ``/mnt/d/massive/stock``), and one model call reviews the day from
structured facts only — what went wrong, and whether the strategy needs
optimising. The review goes to the Lark trades group and next to the
archive; it proposes, it never changes the strategy.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import logging
import math
import os
import re
import statistics
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pipeline import daily_bars
from pipeline.common import atomic_write, closed_day, market_calendar
from pipeline.config import PipelineConfig, load_config

logger = logging.getLogger("pipeline.daily_review")

ARCHIVE_ENV = "TRADINGAGENTS_ARCHIVE_DIR"
DEFAULT_ARCHIVE_DIR = Path("/mnt/d/massive/stock")
NY = ZoneInfo("America/New_York")
#: The review starts once the New York clock is past this, on a weekday.
REVIEW_AFTER = time(17, 0)
#: A started review without a done mark is retried after this.
STUCK_AFTER = timedelta(hours=2)
#: Sessions of history the rolling scoreboard reads.
SCOREBOARD_SESSIONS = 20
#: A move at least this large on the day makes a non-analysed name worth naming.
MISSED_MOVE_PCT = 5.0
#: The model's whole budget: a rejected review's one retry gets what the
#: first call left, so a retry never stretches the watchdog's run.
REVIEW_TIMEOUT_S = 300.0
#: A retry starts only with at least this much of the budget left (a review
#: call takes 25–51 s, 2026-11).
REVIEW_RETRY_MIN_S = 90.0
#: Appended to a rejected review's prompt for its one retry; ``reason`` is the
#: check's own fixed text (ReviewRejected), never the model's.
REVIEW_RETRY_NOTE = ("\n\n上一次的输出没有通过检查（{reason}），已整条作废。请按上面的规则重新输出完整的复盘："
                     "不要写网址、域名或标记标签，引用字段时不要用点号把字段名连起来。")
#: cn: the CSI 300 ETF — Yahoo serves the CSI 300 index (000300.SS) as a
#: single latest bar, so the index never had a day change (2026-11-09).
#: hk: the Tracker Fund (2800.HK, the HSI ETF) — Yahoo lists ^HSI two
#: sessions late at review time and its quote's previousClose lags a session
#: (2026-11-20: 11-18's close on the 11-20 quote), so a missing ^HSI close
#: could never be filled safely; the ETF's quote is right, like 510300.SS's.
BENCHMARKS = {"us": "SPY", "cn": "510300.SS", "hk": "2800.HK"}
#: Scoreboard horizons in sessions, from the close before the decision day.
HORIZONS = (1, 3, 5)
#: Share of a bucket's samples dropped at EACH end for its trimmed mean
#: (int(n × share): none under 10 samples). 2026-11-26: a −75 % CAPR crash
#: in 3 of 37 rows made Underweight's 5d mean −7.34 % (median −2.86 %), and
#: two reviews proposed a rule from that mean alone.
SCOREBOARD_TRIM_SHARE = 0.10
VERDICTS = ("需要优化", "继续观察", "暂不调整")
SEVERITIES = ("高", "中", "低")
#: Size bounds (prompt and check — not the schema: codex sends it in OpenAI
#: strict form, which has no maxLength): one Lark text message, well under
#: the webhook's body limit; a larger review falls back to the facts.
MAX_FIELD_CHARS = 300
MAX_ITEMS = {"issues": 8, "proposals": 5, "watch": 6}
MAX_MESSAGE_CHARS = 6000
#: Links or markup never reach the group (the review text is model output):
#: any scheme, www., a markdown link, an HTML/Lark tag — a plain comparison
#: ("超额>2%", "n<10") is fine — and any domain-like host (research_digest's
#: rule: only a numeric exchange symbol such as 0700.HK passes).
_UNSAFE_TEXT = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://|www\.|\]\("
    # a tag (an HTML or Lark element name, or <!): NVDA<SPY is a comparison
    # (attributes are name or name=value, so "NVDA<SPY 但 MU>SPY" is no tag)
    r"|</?\s*[A-Za-z][A-Za-z0-9-]*(?:\s+[A-Za-z][\w:-]*(?:\s*=\s*[^\s<>]*)?)*\s*/?>"
    r"|<\s*/?\s*(?:a|at|b|i|u|s|p|br|hr|em|font|img|div|span|script|style|iframe|svg|link|meta|form)\b|<\s*!"
    # research_digest's host rules: a host with a path (numeric or not), an
    # IP-like host, a common TLD in any script
    r"|[A-Za-z0-9-]\.[A-Za-z]{2,}/|\d+(?:\.\d+){2,}"
    r"|(?<!\d)\.(?:com|net|org|cn|io|ai|ly|me|co|info|news|top|xyz)(?![A-Za-z])",
    re.IGNORECASE)


def archive_root(config: PipelineConfig | None = None) -> Path:
    raw = os.environ.get(ARCHIVE_ENV, "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_ARCHIVE_DIR


def _benchmark(ticker: str, session: str) -> str:
    return BENCHMARKS["hk"] if ticker.upper().endswith(".HK") else BENCHMARKS[session]


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def _jsonl_rows(path: Path) -> list[dict] | None:
    """The file's JSON-object rows; None when it is missing or cannot be
    read — the archive then keeps what it has (facts read None as no rows)."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _snapshot(config: PipelineConfig, session: str, day: date) -> list[dict]:
    from pipeline.funnel import snapshot_path

    try:
        snap = json.loads(snapshot_path(config.state_dir, session, day).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    entries = snap.get("tickers") if isinstance(snap, dict) else None
    return [e for e in entries if isinstance(e, dict) and e.get("ticker")] if isinstance(entries, list) else []


#: Gate rules without a verdict: the name's daily bars were not read whole.
_NO_VERDICT = ("fetch-error", "data-gap", "gate-error")


def gate_unread(config: PipelineConfig, session: str, day: date) -> dict[str, str]:
    """The slot's names the pool's technical gate gave no verdict, by its rule.
    The fallback events cannot tell: a later reader may have served the name."""
    from pipeline.common import session_for_ticker

    found = {}
    for entry in _snapshot(config, session, day):
        with contextlib.suppress(Exception):  # one malformed row never costs the review
            rule = entry["stages"]["pool"]["details"]["gate_rule"]
            if rule in _NO_VERDICT and session_for_ticker(str(entry["ticker"])) == session:
                found[str(entry["ticker"])] = rule
    return dict(sorted(found.items()))


def _day_tickers(config: PipelineConfig, day: date) -> dict[str, set[str]]:
    """session -> tickers of the day's funnel snapshots."""
    return {session: {str(e["ticker"]) for e in _snapshot(config, session, day)} for session in ("cn", "us")}


#: The price reads share this budget (the review runs inside the watchdog's
#: 15-minute task limit, with the model call's own 300 s): tickers left when
#: it is spent are skipped (their moves read null), never the review.
PRICE_BUDGET_S = 240.0


#: Per market: local zone, the regular close, and a time safely after it.
#: A quote counts as the day's close only when its own last-trade time is on
#: the day at or after the close (less a few minutes), read after the margin.
#: Read margins cover Yahoo's delayed Asian quotes (up to ~30 minutes).
_SESSION_CLOSE = {"cn": ("Asia/Shanghai", time(15, 0), time(16, 0)),
                  "hk": ("Asia/Hong_Kong", time(16, 0), time(17, 0)),
                  "us": ("America/New_York", time(16, 0), time(16, 30))}
#: How long before the close a last trade may be (a closing auction prints
#: just before the bell; a thin name's last trade can be earlier).
CLOSE_TRADE_SLACK = timedelta(minutes=10)
#: The quote's previous close must equal the series' last close before the
#: day within this fraction: else the series misses a session.
QUOTE_PREV_TOLERANCE = 0.002


def _market(ticker: str) -> str:
    upper = ticker.upper()
    if upper.endswith((".SS", ".SZ")):
        return "cn"
    return "hk" if upper.endswith(".HK") or upper == "^HSI" else "us"


def _yahoo_quote(ticker: str) -> tuple[float, datetime, float]:
    """(regular-market price, its trade time, previous close) from Yahoo's
    chart metadata."""
    import yfinance as yf

    handle = yf.Ticker(ticker)
    handle.history(period="5d", interval="1d", auto_adjust=False)
    meta = handle.history_metadata or {}
    return (float(meta["regularMarketPrice"]),
            datetime.fromtimestamp(int(meta["regularMarketTime"]), timezone.utc),
            float(meta["previousClose"]))


def fill_day_close(ticker: str, series: list, day: date, now: datetime, quote=None,
                   reasons: dict | None = None) -> tuple[list, bool]:
    """Yahoo often lists the latest session late (a NaN close, or no row at
    all — 510300.SS and ^HSI on 2026-11-10). After that market's close, the
    quote's regular-market price is the day's close when its own trade time
    is on ``day``, at or after the close less CLOSE_TRADE_SLACK (so a
    holiday, a suspension or an intraday price never passes), and its
    previous close equals the series' last close before the day (the series
    misses no session). Never with a later bar; a listed close is never
    replaced. Returns the series and whether it was filled; ``reasons``
    receives why a missing day close was not filled (the ticker's key)."""
    def unfilled(why: str) -> tuple[list, bool]:
        if reasons is not None:
            reasons[ticker] = why
        return series, False

    if any(d == day and c is not None for d, c in series):
        return series, False  # listed: nothing to fill
    zone_name, close_at, read_after = _SESSION_CLOSE[_market(ticker)]
    zone = ZoneInfo(zone_name)
    if any(d > day for d, _c in series):
        # The market listed a finished later session but not this day: most
        # likely it did not trade (a holiday); never filled. A later session
        # still running (the next Asian session opened before this review)
        # says nothing yet about the day — a fault until it is listed.
        listed = any(d == day for d, _c in series)  # a row with an unusable close is a data fault
        later = min(d for d, _c in series if d > day)
        finished = now.astimezone(zone) >= datetime.combine(later, read_after, tzinfo=zone)
        holiday = any(d < day for d, _c in series) and not listed and finished
        return unfilled("no-session" if holiday else "later-bar")
    if now.astimezone(zone) < datetime.combine(day, read_after, tzinfo=zone):
        return unfilled("before-close")
    prior = [c for d, c in series if d < day and c is not None]
    if not prior:
        return unfilled("no-prior-close")
    try:
        last, traded_at, previous = (quote or _yahoo_quote)(ticker)
        traded = traded_at.astimezone(zone)
    except Exception as exc:
        logger.warning("daily review: quote for %s unavailable (%s)", ticker, type(exc).__name__)
        return unfilled(f"quote-error:{type(exc).__name__}")
    if traded.date() != day:
        return unfilled(f"quote-trade-date:{traded.date().isoformat()}")
    if traded < datetime.combine(day, close_at, tzinfo=zone) - CLOSE_TRADE_SLACK:
        return unfilled(f"quote-before-close:{traded.strftime('%H:%M')}")
    if not all(math.isfinite(v) and v > 0 for v in (last, previous)):
        return unfilled("quote-unusable")
    if abs(previous / prior[-1] - 1) > QUOTE_PREV_TOLERANCE:
        # The series lacks the session before the day (or the quote's previous
        # close is stale): never guessed — a quote's previousClose is not
        # trusted to date a missing session (^HSI's lagged one, 2026-11-20).
        return unfilled("missed-session")
    # Sorted by date only: a duplicate date with an unusable close (None)
    # must never be compared by its close.
    return sorted([(d, c) for d, c in series if d != day] + [(day, last)], key=lambda bar: bar[0]), True


def _asked_once(quote):
    """``quote`` (the default one when None), each symbol read once: every
    source of its closes shares the answer, or the error."""
    answers: dict = {}

    def ask(symbol: str):
        if symbol not in answers:
            try:
                answers[symbol] = (quote or _yahoo_quote)(symbol)
            except Exception as exc:  # fill_day_close logs and records it
                answers[symbol] = exc
        if isinstance(answers[symbol], Exception):
            raise answers[symbol]
        return answers[symbol]

    return ask


# ---------------------------------------------------------------------------
# The US benchmark's read (specs/daily-review.md R2, 2026-12-22): on
# 2026-12-17 Yahoo returned an empty two-month SPY history, and every US
# excess and all 20 scoreboard sessions were empty.
# ---------------------------------------------------------------------------

#: Yahoo reads of SPY: the first, and one more when it raises or its history
#: has a problem (a late day close is the quote's job, never a reason).
BENCHMARK_YAHOO_ATTEMPTS = 2
BENCHMARK_RETRY_PAUSE_S = 3.0
#: Calendar days of history asked of Alpaca: the scoreboard's 60-day window
#: and the close before its oldest decision.
BENCHMARK_HISTORY_DAYS = 75
#: A cache whose newest close is older than this (before the day) is unused.
BENCHMARK_CACHE_MAX_AGE = timedelta(days=10)
#: Calendar days of bars the cache keeps, back from its newest.
BENCHMARK_CACHE_KEEP = timedelta(days=150)
#: Two split-adjusted series agree on a shared date within this fraction;
#: else the cache is replaced, never merged (a split or another adjustment
#: moves every earlier close; SPY's dividends alone ~0.3 % a quarter).
BENCHMARK_AGREE = 0.0005
#: The one adjustment every benchmark source must have: Yahoo's
#: ``auto_adjust=False`` closes are split-adjusted, not dividend-adjusted.
BENCHMARK_ADJUSTMENT = "split"


def _sleep(seconds: float) -> None:
    """The pause before Yahoo's second SPY read (a test seam)."""
    import time as _time

    _time.sleep(seconds)


def _last_final_session(now: datetime) -> date:
    """The newest New York date whose regular session is final at ``now``:
    today from 16:30 New York on (the review's US read margin), else
    yesterday — a running or future session is never a close."""
    zone_name, _close, read_after = _SESSION_CLOSE["us"]
    local = now.astimezone(ZoneInfo(zone_name))
    return local.date() if local.time() >= read_after else local.date() - timedelta(days=1)


def _final_closes(bars, now: datetime) -> list[tuple[date, float | None]]:
    """A benchmark source's bars cut at the last final session, one per date
    in date order, each unusable close kept in place as None (a change never
    spans it). A date listed twice keeps its close only when its usable
    closes agree within BENCHMARK_AGREE; else it is unusable."""
    last = _last_final_session(now)
    found: dict[date, list[float]] = {}
    for d, close in bars:
        if d > last:
            continue
        try:
            value = float(close)
        except (TypeError, ValueError):
            value = math.nan
        found.setdefault(d, []).extend([value] if math.isfinite(value) and value > 0 else [])
    return [(d, values[-1] if values and max(values) / min(values) - 1 <= BENCHMARK_AGREE else None)
            for d, values in sorted(found.items())]


def _sessions_between(after: date, before: date) -> list[date]:
    """The regular NYSE sessions strictly between two dates (one-off closures
    are not known by rule: see :func:`_confirmed_closures`)."""
    return [d for n in range(1, (before - after).days) if closed_day("us", d := after + timedelta(days=n)) is None]


def _omitted_sessions(series: list) -> set[date]:
    """The regular sessions inside a series' own range with no row at all."""
    listed = {d for d, _c in series}
    return set(_sessions_between(min(listed), max(listed))) - listed if listed else set()


def _with_slots(series: list, closed: frozenset | set = frozenset()) -> list:
    """The series with a None row for each omitted session (``closed``: known
    one-off closures), so no change or horizon ever jumps over one."""
    return sorted([*series, *((d, None) for d in _omitted_sessions(series) - closed)], key=lambda bar: bar[0])


def _confirmed_closures(reads: list[tuple[str, list]], known: set[date]) -> set[date]:
    """One-off closures: regular sessions both Yahoo and Alpaca omit inside
    their own ranges, that no read lists (even without a usable close) and
    ``known`` (the cache's sessions) does not hold."""
    omitted: dict[str, set[date]] = {}
    for name, raw in reads:
        omitted.setdefault(name, set()).update(_omitted_sessions(raw))
    listed = {d for _name, raw in reads for d, _c in raw}
    return (omitted.get("yahoo", set()) & omitted.get("alpaca", set())) - listed - known


def benchmark_problem(series: list, day: date, now: datetime, *, need_day: bool = True,
                      need_history: bool = False, closed: frozenset | set = frozenset()) -> str | None:
    """Why a benchmark series cannot serve the review of ``day`` as it is
    (specs/daily-review.md R2), else None. ``need_day`` adds ``day-missing``:
    after the US read margin, no close for the day and no later bar.
    ``need_history`` adds ``short``: fewer closes before the day than the
    scoreboard's sessions. ``closed``: known one-off closures."""
    series = _with_slots(series, closed)
    usable = [d for d, c in series if c is not None]
    if not usable:
        return "no-usable-close"
    later = any(d > day for d, _c in series)
    gap = next((d for d, c in series if c is None and (d < day or (d == day and later))), None)
    if gap is not None:
        return f"gap:{gap.isoformat()}"
    before = [d for d in usable if d < day]
    if not before:
        return "no-prior-close"
    if max(usable) < day and set(_sessions_between(max(usable), day)) - closed:
        return f"stale:{max(usable).isoformat()}"
    if need_history and len(before) < SCOREBOARD_SESSIONS:
        return f"short:{before[0].isoformat()}"
    zone = ZoneInfo(_SESSION_CLOSE["us"][0])
    if (need_day and day not in usable and not later
            and now.astimezone(zone) >= datetime.combine(day, _SESSION_CLOSE["us"][2], tzinfo=zone)):
        return "day-missing"
    return None


def _alpaca_split_closes(ticker: str, start: date, now: datetime) -> list[tuple[date, float]]:
    """Alpaca SIP daily closes from ``start``, split-adjusted only — the
    review's Yahoo basis, never the OHLCV fallback's split-and-dividend
    default. Raises like the adapter (no keys: VendorNotConfiguredError)."""
    from tradingagents.dataflows import alpaca_bars

    frame = alpaca_bars.fetch_daily_ohlcv(ticker, datetime(start.year, start.month, start.day, tzinfo=timezone.utc),
                                          now=now, adjustment=BENCHMARK_ADJUSTMENT)
    return [(stamp.date(), float(close)) for stamp, close in zip(frame["Date"], frame["Close"], strict=True)]


def _load_benchmark_cache(path: Path, ticker: str) -> tuple[list[tuple[date, float]] | None, str, str | None]:
    """(bars, written_at, why not): the cached bars when the file is the
    ticker's, split-adjusted, dated strictly upward and every close usable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "", "missing"
    except (OSError, ValueError):
        return None, "", "unreadable"
    try:
        if data.get("ticker") != ticker or data.get("adjustment") != BENCHMARK_ADJUSTMENT:
            return None, "", "invalid"
        bars = [(date.fromisoformat(str(d)), float(c)) for d, c in data["bars"]]
    except (AttributeError, KeyError, TypeError, ValueError):
        return None, "", "invalid"
    if (not bars or not all(math.isfinite(c) and c > 0 for _d, c in bars)
            or any(a[0] >= b[0] for a, b in zip(bars, bars[1:], strict=False))):
        return None, "", "invalid"
    return bars, str(data.get("written_at") or ""), None


def _write_benchmark_cache(path: Path, ticker: str, series: list, source: str, now: datetime) -> None:
    """Keep the bars of a series whose history had no problem, up to its
    first unusable close: merged with the cached bars only when every shared
    date agrees within BENCHMARK_AGREE, else they replace them — unless they
    end before the cache does (an older read never erases newer bars).
    Atomic; a failed write is a warning, never the review's."""
    fresh: dict[date, float] = {}
    for d, close in series:
        if close is None:
            break
        fresh[d] = close
    if not fresh:
        return
    old, _written, _why = _load_benchmark_cache(path, ticker)
    merged = dict(fresh)
    if old:
        cached = dict(old)
        shared = [d for d in fresh if d in cached]
        if shared and all(abs(fresh[d] / cached[d] - 1) <= BENCHMARK_AGREE for d in shared):
            merged = {**cached, **fresh}
        elif max(fresh) < max(cached):
            return
    newest = max(merged)
    bars = [[d.isoformat(), merged[d]] for d in sorted(merged) if newest - d <= BENCHMARK_CACHE_KEEP]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps({"ticker": ticker, "adjustment": BENCHMARK_ADJUSTMENT, "source": source,
                                       "written_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
                                       "bars": bars}) + "\n")
    except OSError as exc:
        logger.warning("daily review: benchmark cache not written (%s)", type(exc).__name__)


def _read_benchmark(ticker: str, read, day: date, now: datetime, *, quote, deadline: float, monotonic,
                    secondary=None, cache_path: Path | None = None, fill_close: bool = True) -> dict:
    """The US benchmark's series for the review of ``day``: Yahoo (one more
    read on an error or a history problem), then ``secondary`` (Alpaca's
    split-only SIP bars), then the cache of the last complete read — the
    first without a :func:`benchmark_problem` kept, else the best; sources are
    never mixed, and a session a source omitted is a None row in its series.
    With a longer source to turn to (``secondary`` or a cache) a history
    short of the scoreboard's sessions is a problem too; a short one is
    never cached. Each series gets the day's quote fill. Returns ``series`` (None: nothing read), ``filled``, ``unfilled``
    (why the day close was not filled), ``failure`` and ``provenance`` (None
    when Yahoo's first answer served without a problem)."""
    tried: dict[str, str | None] = {}  # source -> its problem (None: none) or why it was not read
    reads: list[tuple[str, list]] = []  # every series read, in order
    best: dict | None = None
    cached, cached_at, cache_why = (None, "", None) if cache_path is None else _load_benchmark_cache(cache_path, ticker)
    need_history = secondary is not None or cached is not None
    known = {d for d, _c in cached or []}  # sessions already seen to trade, whatever the cache's age
    closed: set[date] = set()

    def choose() -> None:
        """Judge every read again (a second source may confirm a closure)."""
        nonlocal best, closed
        best, closed = None, _confirmed_closures(reads, known)
        for name, raw in reads:
            series, filled, reasons = _with_slots(raw, closed), False, {}
            if fill_close:
                series, filled = fill_day_close(ticker, series, day, now, quote, reasons)
                series = _with_slots(series, closed)  # a session omitted between the last bar and the filled day
            problem = benchmark_problem(series, day, now, need_history=need_history, closed=closed)
            usable = [d for d, c in series if c is not None]
            enough = not need_history or sum(d < day for d in usable) >= SCOREBOARD_SESSIONS
            rank = (problem is None, enough, day in usable, max(usable, default=date.min),
                    -sum(c is None for _d, c in series))
            if best is None or rank > best["rank"]:
                best = {"rank": rank, "source": name, "raw": raw, "series": series, "filled": filled,
                        "unfilled": reasons.get(ticker), "problem": problem}
            tried[name] = problem

    def history_problem(raw: list, need_history: bool = need_history) -> str | None:
        return benchmark_problem(raw, day, now, need_day=False, need_history=need_history, closed=closed)

    attempts = 0
    for attempt in range(1, BENCHMARK_YAHOO_ATTEMPTS + 1):
        if attempt > 1:
            if monotonic() + BENCHMARK_RETRY_PAUSE_S > deadline:
                break
            _sleep(BENCHMARK_RETRY_PAUSE_S)
        attempts = attempt
        try:
            raw = _final_closes(read(ticker), now)
        except Exception as exc:
            logger.warning("daily review: closes for %s unavailable (%s, read %d)", ticker, type(exc).__name__,
                           attempt)
            tried["yahoo"] = type(exc).__name__
            continue
        reads.append(("yahoo", raw))
        choose()
        history = history_problem(raw)
        if history is None:
            break
        logger.warning("daily review: closes for %s unusable (%s, read %d)", ticker, history, attempt)
    if (best is None or best["problem"] is not None) and secondary is not None:
        from tradingagents.dataflows import alpaca_bars

        # The adapter's worst case: a request, its pause and the one retry.
        if monotonic() + 2 * alpaca_bars.REQUEST_DEADLINE_S + alpaca_bars.RETRY_PAUSE_S > deadline:
            tried["alpaca"] = "budget"
        else:
            try:
                reads.append(("alpaca", _final_closes(
                    secondary(ticker, day - timedelta(days=BENCHMARK_HISTORY_DAYS), now), now)))
                choose()
            except Exception as exc:
                why = "no-keys" if type(exc).__name__ == "VendorNotConfiguredError" else type(exc).__name__
                (logger.info if why == "no-keys" else logger.warning)(
                    "daily review: Alpaca closes for %s unavailable (%s)", ticker, why)
                tried["alpaca"] = why
    if (best is None or best["problem"] is not None) and cache_path is not None:
        if cached is None:
            tried["cache"] = cache_why
        elif day - cached[-1][0] > BENCHMARK_CACHE_MAX_AGE:
            tried["cache"] = f"stale:{cached[-1][0].isoformat()}"
        else:
            reads.append(("cache", _final_closes(cached, now)))
            choose()
    if best is None or not any(c is not None for _d, c in best["series"]):  # nothing usable anywhere
        return {"series": None, "filled": False, "unfilled": None,
                "failure": tried.get("yahoo") or "no-usable-close",
                "provenance": {"source": None, "adjustment": BENCHMARK_ADJUSTMENT, "yahoo_attempts": attempts,
                               "through": None, "problem": None,
                               "not_used": {k: v for k, v in tried.items() if v is not None}}}
    source = best["source"]
    if source != "cache" and cache_path is not None and history_problem(best["raw"], True) is None:
        _write_benchmark_cache(cache_path, ticker, _with_slots(best["raw"], closed), source, now)
    usable = [d for d, c in best["series"] if c is not None]
    provenance = None
    if source != "yahoo" or attempts > 1 or best["problem"] is not None:
        provenance = {"source": source, "adjustment": BENCHMARK_ADJUSTMENT, "yahoo_attempts": attempts,
                      "through": max(usable).isoformat() if usable else None, "problem": best["problem"],
                      "not_used": {k: v for k, v in tried.items() if k != source and v is not None}}
        if source == "cache":
            provenance["cached_at"] = cached_at
    return {"series": best["series"], "filled": best["filled"], "unfilled": best["unfilled"],
            "failure": None, "provenance": provenance}


def _yahoo_closes(ticker: str) -> list[tuple[date, float]]:
    """Yahoo's closes over about two months, adjusted for splits: right for
    returns, so a split (SNDK 8:1, 2026-11-20) costs the review no name."""
    return [(bar[0], bar[4]) for bar in daily_bars.yahoo(ticker, "2mo").rows]


class _SecondSource:
    """``secondary``'s closes for the US names whose Yahoo series lacks a close
    of a recent session the benchmark traded (``day`` the newest one)."""

    def __init__(self, secondary, day: date, now: datetime, deadline: float, monotonic) -> None:
        self.secondary, self.day, self.now = secondary, day, now
        self.deadline, self.monotonic = deadline, monotonic
        self.failures = 0  # in a row: each can take two request deadlines
        self.served: list[str] = []

    def series(self, ticker: str, series: list, traded: set[date]) -> list | None:
        """The source's whole series when it prices the day and ``series``
        does not, or else more of the scoreboard's sessions (the newest of
        ``traded``); None to keep ``series``, as when the two are not adjusted
        alike."""
        recent = set(sorted(traded)[-SCOREBOARD_SESSIONS - 1:])

        def priced(rows: list) -> tuple[bool, int]:
            days = {d for d, c in rows if c is not None} & recent
            return self.day in days, len(days)

        if priced(series)[1] == len(recent) or self.failures >= daily_bars.MAX_FAILURES:
            return None
        from tradingagents.dataflows import alpaca_bars

        if self.monotonic() + 2 * alpaca_bars.REQUEST_DEADLINE_S + alpaca_bars.RETRY_PAUSE_S > self.deadline:
            return None
        try:
            start = self.day - timedelta(days=BENCHMARK_HISTORY_DAYS)
            other = _final_closes(self.secondary(ticker, start, self.now), self.now)
        except Exception as exc:
            logger.warning("daily review: Alpaca closes for %s unavailable (%s)", ticker, type(exc).__name__)
            # A symbol it has no bars for, or does not know, says nothing about the next one.
            self.failures += type(exc).__name__ != "NoMarketDataError"
            return None
        self.failures = 0
        if priced(other) <= priced(series):
            return None
        if not daily_bars.same_scale(*({d: c for d, c in rows if c is not None and d in recent}
                                       for rows in (series, other))):
            logger.warning("daily review: Alpaca closes for %s are adjusted differently from Yahoo's", ticker)
            return None
        self.served.append(ticker)
        return other


def closes(tickers: set[str], fetch=None, budget_s: float = PRICE_BUDGET_S, *, first=(),
           stats: dict | None = None, day: date | None = None, quote=None,
           now: datetime | None = None, fill: set[str] | None = None, secondary=None,
           benchmark_cache: Path | None = None) -> dict[str, list[tuple[date, float]]]:
    """ticker -> clean daily closes (the price tape's source); a ticker whose
    read fails is left out (never an empty series). ``first`` (in order) is
    read before the rest, so a spent budget skips the oldest names, never the
    benchmarks or the day's; ``stats`` receives the skipped, failed and
    quote-filled counts. With ``day``, a close Yahoo has not listed yet is
    filled from the quote after that market's close (fill_day_close) — for
    the ``fill`` names only when given (the benchmarks and the day's names:
    one quote round trip each, from the shared budget). With ``day``, the US
    benchmark is read by :func:`_read_benchmark` (``secondary``: Alpaca's
    split-only closes; ``benchmark_cache``: the cache directory), and a
    degraded read is described in ``stats["benchmark"]``. Its sessions are
    then the calendar of the US names after it: one a name's series lacks is
    a None row, so no change spans it, and a name lacking any is read again
    from ``secondary``, whole (``stats["alpaca_tickers"]``), while
    :func:`daily_bars.fallback_on`."""
    import time as _time

    order = [t for t in dict.fromkeys(first) if t in tickers] + sorted(set(tickers) - set(first))
    out, failed, skipped, filled = {}, 0, 0, []
    failed_names: dict[str, str] = {}  # ticker -> why its read failed
    unfilled: dict[str, str] = {}  # ticker -> why its missing day close was not filled
    benchmark: dict[str, dict] = {}  # ticker -> how its degraded read was served
    now = now or datetime.now(timezone.utc)
    deadline = _time.monotonic() + budget_s
    read = fetch or _yahoo_closes
    traded: set[date] = set()  # the benchmark's sessions up to the day, once it is read
    second = None
    if day is not None and secondary is not None and daily_bars.fallback_on():
        second = _SecondSource(secondary, day, now, deadline, _time.monotonic)
    quote = _asked_once(quote)
    for i, ticker in enumerate(order):
        if _time.monotonic() > deadline:
            skipped = len(order) - i
            logger.warning("daily review: price budget spent — %d tickers skipped", skipped)
            break
        fill_close = day is not None and (fill is None or ticker in fill)
        failure = "no-usable-close"
        if day is not None and ticker == BENCHMARKS["us"]:
            got = _read_benchmark(ticker, read, day, now, quote=quote, deadline=deadline, monotonic=_time.monotonic,
                                  secondary=secondary, fill_close=fill_close,
                                  cache_path=None if benchmark_cache is None else benchmark_cache / f"{ticker}.json")
            if got["provenance"] is not None:
                benchmark[ticker] = got["provenance"]
            if got["series"] is None:
                failed += 1
                failed_names[ticker] = got["failure"]
                continue
            series = got["series"]
            traded = {d for d, c in series if c is not None and d <= day}
            if got["filled"]:
                filled.append(ticker)
            if got["unfilled"]:
                unfilled[ticker] = got["unfilled"]
        else:
            series, was_filled = [], False
            try:
                # An unusable close stays in place as None: a change never spans it.
                series = [(d, c if c == c and c > 0 else None) for d, c in read(ticker)]
            except Exception as exc:
                logger.warning("daily review: closes for %s unavailable (%s)", ticker, type(exc).__name__)
                failure = type(exc).__name__
            else:
                if fill_close:
                    series, was_filled = fill_day_close(ticker, series, day, now, quote, unfilled)
            if traded and market_calendar().is_us_listing(ticker):
                other = None if second is None else second.series(ticker, series, traded)
                if other is not None:
                    series, was_filled = other, False
                    unfilled.pop(ticker, None)
                    if fill_close:
                        series, was_filled = fill_day_close(ticker, series, day, now, quote, unfilled)
                listed = {d for d, _c in series}
                omitted = [(d, None) for d in traded - listed if listed and min(listed) < d < max(listed)]
                series = sorted([*series, *omitted], key=lambda bar: bar[0])
            if was_filled:
                filled.append(ticker)
        if any(c is not None for _d, c in series):
            out[ticker] = series
            before = [c for d, c in series if day is not None and d < day]
            if (day is not None and (fill is None or ticker in fill) and ticker not in unfilled and before
                    and before[-1] is None and any(d == day and c is not None for d, c in series)):
                unfilled[ticker] = "previous-close-missing"  # the day is listed, its change still unknown
        else:
            failed += 1
            failed_names[ticker] = failure
    if stats is not None:
        stats.update(skipped=skipped, failed=failed, quote_filled=len(filled), quote_filled_tickers=sorted(filled),
                     failed_tickers=dict(sorted(failed_names.items())), unfilled=dict(sorted(unfilled.items())))
        if benchmark:
            stats["benchmark"] = benchmark
        if second is not None and second.served:
            stats["alpaca_tickers"] = sorted(second.served)
    return out


def day_change(series: list[tuple[date, float]], day: date) -> float | None:
    """% change of the session on ``day`` vs the previous session's close;
    None when either close is missing (never a move across a gap)."""
    for i, (d, close) in enumerate(series):
        if d == day and i > 0 and close is not None and series[i - 1][1] is not None:
            return (close / series[i - 1][1] - 1) * 100
    return None


def _previous_date(series: list[tuple[date, float]], day: date) -> date | None:
    dates = [d for d, _c in series]
    return dates[dates.index(day) - 1] if day in dates and dates.index(day) > 0 else None


def name_change(prices: dict, ticker: str, session: str, day: date) -> float | None:
    """The name's change on ``day``, None when its previous bar is not the
    benchmark's previous session (a suspension with no bar, or a session
    both omit, a None row of the benchmark): never a move across a gap.
    Without the benchmark's bars the name's own stand."""
    series = prices.get(ticker, [])
    move = day_change(series, day)
    bench = prices.get(_benchmark(ticker, session), [])
    if move is None or ticker in BENCHMARKS.values() or _previous_date(bench, day) is None:
        return move
    return move if _previous_date(series, day) == _previous_date(bench, day) else None


def _ny_date(stamp: object) -> date | None:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).astimezone(NY).date()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# R1 — archive
# ---------------------------------------------------------------------------


def _copy(src: Path, dest: Path, counts: dict[str, int], category: str) -> None:
    try:
        data = src.read_bytes()
    except OSError:
        counts[f"{category}:missing"] += 1
        return
    if not data and dest.exists() and dest.stat().st_size:
        counts[f"{category}:missing"] += 1  # an empty source never replaces an archived copy
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not (dest.exists() and dest.read_bytes() == data):
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    counts[category] += 1


def _write(dest: Path, text: str | None, counts: dict[str, int], category: str) -> None:
    """Write ``text``; None means the input could not be read, and an empty
    text never replaces a non-empty archived file: the archived file is then
    kept as it is and the category counts as missing."""
    if text is None or (not text and dest.exists() and dest.stat().st_size):
        counts[f"{category}:missing"] += 1  # an empty read (a truncated ledger) never empties the archive
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(dest, text)
    counts[category] += 1


def _jsonl_text(rows: list[dict] | None) -> str | None:
    return None if rows is None else "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows)


def _usage_log() -> Path:
    from pipeline.claude_cli import usage_log_path

    return usage_log_path()


def _today_new_york() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def archive_day(config: PipelineConfig, day: date, *, broker=None, fetch=None,
                prices: dict[str, list[tuple[date, float]]] | None = None,
                quote_filled: list[str] | None = None) -> dict[str, int]:
    """Archive ``day`` under ``<root>/<category>/<day>/``; returns counts per
    category (``<category>:missing`` for an input skipped or unreadable — an
    archived file is never replaced by an empty one). Never raises on input.
    ``quote_filled`` names the closes in ``prices`` that came from the quote
    (the review's own read), so the marker records them too."""

    root, iso = archive_root(config), day.isoformat()
    counts: dict[str, int] = defaultdict(int)
    try:
        _archive_into(config, day, root, iso, counts, broker=broker, fetch=fetch, prices=prices,
                      quote_filled=quote_filled)
    except OSError as exc:  # the root itself is unwritable (a missing drive, a full disk)
        logger.warning("daily review: archive root unwritable (%s)", type(exc).__name__)
        counts["error"] += 1
    return dict(counts)


def _archive_into(config, day, root, iso, counts, *, broker, fetch, prices, quote_filled=None) -> None:
    from pipeline.funnel import snapshot_path

    for session in ("cn", "us"):
        base = config.macro_brief_dir / f"{iso}.{session}"
        _copy(Path(f"{base}.md"), root / "macro_briefs" / iso / f"{session}.md", counts, "macro_briefs")
        _copy(Path(f"{base}.eval.json"), root / "macro_briefs" / iso / f"{session}.eval.json", counts, "macro_briefs")
        _copy(snapshot_path(config.state_dir, session, day), root / "funnel" / iso / f"{session}.json", counts, "funnel")
        _copy(config.state_dir / "research_digest" / session / f"{iso}.txt",
              root / "digests" / iso / f"{session}.txt", counts, "digests")
    briefs: list[Path] = []
    try:
        briefs = sorted(config.ticker_brief_dir.glob(f"*/{iso}.md"))
    except OSError:
        counts["ticker_briefs:missing"] += 1
    for brief in briefs:  # a write failure propagates: the day is not done
        ticker = brief.parent.name
        _copy(brief, root / "ticker_briefs" / iso / f"{ticker}.md", counts, "ticker_briefs")
        _copy(brief.with_name(f"{iso}.eval.json"), root / "ticker_briefs" / iso / f"{ticker}.eval.json",
              counts, "ticker_briefs")
    decisions = _jsonl_rows(config.ledger_dir / "decisions.jsonl")
    _write(root / "decisions" / iso / "decisions.jsonl",
           _jsonl_text(None if decisions is None else [r for r in decisions if r.get("date") == iso]),
           counts, "decisions")
    orders = _jsonl_rows(config.ledger_dir / "orders.jsonl")
    _write(root / "orders" / iso / "orders.jsonl", _jsonl_text(None if orders is None else [
        r for r in orders if str(r.get("client_order_id") or r.get("run_id") or "").startswith(iso)]),
        counts, "orders")
    cli = _jsonl_rows(_usage_log())
    _write(root / "llm_usage" / iso / "cli.jsonl",
           _jsonl_text(None if cli is None else [r for r in cli if _ny_date(r.get("ts")) == day]), counts, "llm_usage")
    analysis = _jsonl_rows(config.state_dir / "llm_usage.jsonl")
    _write(root / "llm_usage" / iso / "analysis.jsonl",
           _jsonl_text(None if analysis is None else [r for r in analysis if r.get("date") == iso]),
           counts, "llm_usage")
    # The shadow influencer calls, as kept that day: copied only on the day
    # itself (a later archive of an older day would file later outcomes).
    if day == _today_new_york():
        try:
            stores = sorted((config.state_dir / "influencers").glob("*.jsonl"))
        except OSError:  # an unreadable store is missing input; a failed write still undoes the day
            stores = []
            counts["influencers:missing"] += 1
        for store in stores:
            _copy(store, root / "influencers" / iso / store.name, counts, "influencers")
    tickers = set().union(*_day_tickers(config, day).values()) | set(BENCHMARKS.values())
    fetched: dict = {}
    handed = prices is not None  # the review's own read: its quote fills are these prices'
    if prices is None:
        prices = closes(tickers, fetch, first=BENCHMARKS.values(), day=day, stats=fetched)
    # The names whose archived close came from the quote — this run's own
    # fills, or the review's (``quote_filled``) when it hands its prices
    # over: an older marker keeps a name until this run refreshes its row
    # from a listed close (closes.csv never drops a row, so neither does the
    # marker). Every archive run writes it, so no path leaves a row unnamed.
    marker = root / "prices" / iso / "quote_filled.json"
    filled = {t for t in (*fetched.get("quote_filled_tickers", []), *((quote_filled or []) if handed else []))
              if t in tickers}
    listed = {t for t, series in prices.items() if t in tickers and t not in filled
              and any(d == day and c is not None for d, c in series)}
    try:
        loaded = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        loaded = []
    older = {name for name in loaded if isinstance(name, str)} if isinstance(loaded, list) else set()
    _write(marker, json.dumps(sorted((older - listed) | filled)), counts, "prices")
    session_of = {t: session for session, names in _day_tickers(config, day).items() for t in names}
    rows = [[iso, ticker, f"{close:.4f}",
             "" if (c := name_change(prices, ticker, session_of.get(ticker, "us"), day)) is None else f"{c:.2f}"]
            for ticker, series in sorted(prices.items()) if ticker in tickers
            for d, close in series if d == day and close is not None]
    dest = root / "prices" / iso / "closes.csv"
    merged: dict[str, list[str]] = {}
    with contextlib.suppress(OSError, UnicodeDecodeError):
        for row in list(csv.reader(dest.read_text(encoding="utf-8").splitlines()))[1:]:
            if len(row) == 4:
                merged[row[1]] = row
    before = len(merged)
    merged.update({row[1]: row for row in rows})  # re-archiving adds or refreshes rows, never drops one
    if rows:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["date", "ticker", "close", "change_pct"])
        writer.writerows(row for _ticker, row in sorted(merged.items()))
        _write(dest, buf.getvalue(), counts, "prices")
        if len(rows) < before:
            counts["prices:missing"] += before - len(rows)
    else:  # no closes read (a network failure, a date older than the data): keep what is there
        _write(dest, None, counts, "prices")
    if broker is not None:
        for name, read in (("account", broker.account), ("positions", broker.positions)):
            try:
                value = read()
                data = value.model_dump() if hasattr(value, "model_dump") else (
                    [v.model_dump() if hasattr(v, "model_dump") else dict(v) for v in value]
                    if isinstance(value, list) else dict(value))
                _write(root / "broker" / iso / f"{name}.json", json.dumps(data, default=str, indent=1), counts,
                       "broker")
            except Exception as exc:
                logger.warning("daily review: broker %s unavailable (%s)", name, type(exc).__name__)
                counts["broker:missing"] += 1
        fills = _fills(broker, day)
        _write(root / "broker" / iso / "fills.json", None if fills is None else json.dumps(fills, default=str, indent=1),
               counts, "broker")


def _fills(broker, day: date) -> list[dict] | None:
    try:
        start = datetime(day.year, day.month, day.day, tzinfo=NY).astimezone(timezone.utc)
        return [f for f in broker.fills_since(start)
                if _ny_date((f if isinstance(f, dict) else {}).get("transaction_time")) == day]
    except Exception as exc:
        logger.warning("daily review: fills unavailable (%s)", type(exc).__name__)
        return None


def _fill_kinds(broker, fills: list) -> dict[str, str]:
    """order id -> the order a fill came from: ``entry`` / ``close`` (pipeline
    orders), ``stop`` / ``target`` (bracket legs), ``other`` (e.g. a manual
    order) — the trade notifications' own classification; an order that
    cannot be read stays out (its fills read ``unknown``)."""
    from pipeline.trade_notify import order_view

    kinds: dict[str, str] = {}
    for fill in fills:
        order_id = str((fill if isinstance(fill, dict) else {}).get("order_id") or "")
        if not order_id or order_id in kinds:
            continue
        try:
            kinds[order_id] = order_view(broker.order(order_id)).kind
        except Exception as exc:
            logger.warning("daily review: order for a fill unavailable (%s)", type(exc).__name__)
    return kinds


# ---------------------------------------------------------------------------
# R2 — facts and review
# ---------------------------------------------------------------------------


def _code(stages: dict, name: str) -> str | None:
    stage = stages.get(name)
    return stage.get("code") if isinstance(stage, dict) else None


def _names(config: PipelineConfig, session: str, day: date) -> list[dict]:
    """Structured per-name facts of a slot — never brief prose. Every funnel
    entry of the slot's own session is listed (a name without a brief too:
    a failed collection or a watch name can still be a missed move)."""
    from pipeline import research_digest as rd
    from pipeline.common import session_for_ticker

    tickers = {t.ticker: t for t in rd._tickers(config, session, day)[0]}
    rows = _jsonl_rows(config.ledger_dir / "decisions.jsonl") or []
    briefs_used = {str(r.get("run_id")): str(((r.get("inputs") or {}).get("ticker_brief") or {}).get("path") or "")
                   for r in rows if r.get("date") == day.isoformat() and isinstance(r.get("inputs"), dict)}
    out = []
    for entry in _snapshot(config, session, day):
        ticker = str(entry["ticker"])
        try:
            if session_for_ticker(ticker) != session:
                continue
            stages = entry.get("stages") if isinstance(entry.get("stages"), dict) else {}
            t = tickers.get(ticker)
            impact = rd._last_impact(t.body) if t is not None and t.has_brief else None
            decide = t.decide if t is not None else None
            details = (decide or {}).get("details") or {}
            used = briefs_used.get(str(details.get("run_id")), "")
            out.append({
                "ticker": ticker, "impact": impact[0] if impact else None,
                "score": t.score if t is not None else None, "has_brief": bool(t is not None and t.has_brief),
                "layer": entry.get("layer"), "collect": _code(stages, "collect"),
                "eval": _code(stages, "evaluate"),
                # the runner's own code (core / core-pair / catalyst / below-threshold …)
                "trigger": _code(stages, "trigger") or (t.trigger if t is not None else None),
                # a decision made on an older brief (served stale, contract gap = 1)
                "brief_used": (used.split("/")[-1].removesuffix(".md")
                               if used and day.isoformat() not in used else None),
                "decision": (decide or {}).get("code"), "rm_rating": details.get("rm_rating"),
                "pm_rating": details.get("pm_rating"),
                "arm": details.get("arm"), "final": t.final if t is not None else entry.get("final"),
                "execute": (t.execute or {}).get("code") if t is not None and isinstance(t.execute, dict) else None,
            })
        except Exception as exc:  # one malformed row never costs the review
            logger.warning("daily review: skipped a malformed funnel row (%s)", type(exc).__name__)
    return out


def _with_moves(names: list[dict], session: str, day: date, prices: dict) -> list[dict]:
    for row in names:
        move = name_change(prices, row["ticker"], session, day)
        bench = day_change(prices.get(_benchmark(row["ticker"], session), []), day)
        row["move_pct"] = None if move is None else round(move, 2)
        row["excess_pct"] = None if move is None or bench is None else round(move - bench, 2)
    return names


def forward_excess(prices: dict, ticker: str, session: str, day: date, sessions: int) -> float | None:
    """% excess vs the benchmark from the close before ``day`` to the close
    of the ``sessions``-th session from ``day`` on (the benchmark's bars are
    the calendar). None until that session has closed, or when the start or
    end close (the name's or the benchmark's) is missing; only those two
    closes are needed, so a missing bar inside the span does not matter."""
    bench = prices.get(_benchmark(ticker, session), [])
    dates = [d for d, _c in bench]
    if day not in dates:
        return None
    i = dates.index(day)
    if i == 0 or i + sessions - 1 >= len(dates):
        return None
    start, end = bench[i - 1], bench[i + sessions - 1]
    closes_by_date = dict(prices.get(ticker, []))
    t0, t1 = closes_by_date.get(start[0]), closes_by_date.get(end[0])
    if None in (start[1], end[1], t0, t1):
        return None
    return ((t1 / t0 - 1) - (end[1] / start[1] - 1)) * 100


def _scoreboard(config: PipelineConfig, day: date, prices: dict) -> dict:
    """Rolling, over the last SCOREBOARD_SESSIONS us sessions with a funnel
    snapshot: the excess return after each decision over HORIZONS sessions
    (from the close before the pre-market decision, so the first includes
    the overnight gap before the 09:45 execution), by decision, brief impact
    word, Research Manager rating and PM rating. A horizon not yet closed is
    left out of its bucket (:func:`history_prices` hands over no bar after
    the reviewed day).
    Each bucket has its mean, median, trimmed mean (SCOREBOARD_TRIM_SHARE)
    and distinct tickers next to its count (see :func:`bucket_stats`)."""
    kinds = ("decision", "impact", "rm_rating", "pm_rating")
    buckets = {h: {kind: defaultdict(list) for kind in kinds} for h in HORIZONS}
    d, seen = day, 0
    while seen < SCOREBOARD_SESSIONS and (day - d).days < 60:
        if closed_day("us", d) is None:  # a us slot run on a holiday (until 2026-12-25) decided nothing to score
            try:
                names = _names(config, "us", d)
            except Exception as exc:
                logger.warning("daily review: scoreboard skipped %s (%s)", d, type(exc).__name__)
                names = []
            if names:
                seen += 1
            for row in names:
                for h in HORIZONS:
                    excess = forward_excess(prices, row["ticker"], "us", d, h)
                    if excess is None:
                        continue
                    for kind in kinds:
                        if row[kind]:
                            buckets[h][kind][row[kind]].append((row["ticker"], excess))
        d -= timedelta(days=1)
    return {"sessions": seen,
            "definition": "directional only, never trade profit: excess vs SPY over 1/3/5 sessions from the close "
                          "before the decision (overnight gap included), brief and feeds arms mixed",
            "horizons": {f"{h}d": {kind: {key: bucket_stats(v) for key, v in sorted(group.items())}
                                   for kind, group in buckets[h].items()} for h in HORIZONS}}


def bucket_stats(samples: list[tuple[str, float]]) -> dict:
    """One scoreboard bucket from its ``(ticker, excess %)`` samples: the
    count, the mean, the median, the mean with int(n × SCOREBOARD_TRIM_SHARE)
    samples dropped at each end, and the distinct tickers (one name's
    consecutive days overlap, so ``tickers`` is the independent count)."""
    values = sorted(x for _t, x in samples)
    n, cut = len(values), int(len(values) * SCOREBOARD_TRIM_SHARE)
    kept = values[cut:n - cut]
    return {"n": n, "mean_excess_pct": round(sum(values) / n, 2),
            "median_excess_pct": round(statistics.median(values), 2),
            "trimmed_mean_excess_pct": round(sum(kept) / len(kept), 2),
            "tickers": len({t.upper() for t, _x in samples})}


def _decide_details(config: PipelineConfig, day: date) -> list[dict]:
    """``details`` of each us decide event of the day (the stage's own when
    it lists no events)."""
    out: list[dict] = []
    for entry in _snapshot(config, "us", day):
        stages = entry.get("stages")
        decide = stages.get("decide") if isinstance(stages, dict) else None
        if not isinstance(decide, dict):
            continue
        events = decide.get("events")
        out += [e["details"] for e in (events if isinstance(events, list) and events else [decide])
                if isinstance(e, dict) and isinstance(e.get("details"), dict)]
    return out


def trader_pm_funnel(config: PipelineConfig, day: date) -> dict[str, int] | None:
    """What the Research Manager, the PM and the Trader each said in the
    day's scheduled US brief-arm decisions, before any gate
    (specs/daily-review.md R2); None when the ledger cannot be read."""
    from pipeline.execution_adapter import _latest_attempts, load_decision_records
    from pipeline.run_one import normalize_decision

    if _jsonl_rows(config.ledger_dir / "decisions.jsonl") is None:
        return None
    records = load_decision_records(config.ledger_dir)
    scheduled = _latest_attempts([
        r for r in records if r.session == "us" and r.date == day and r.trigger != "manual"
        and r.decided_at.astimezone(NY).date() <= day])
    brief = [r for r in scheduled if r.arm == "brief"]
    details = _decide_details(config, day)
    said = {str(d.get("run_id")): d for d in details}
    known = {r.run_id for r in records}
    counts = dict.fromkeys(("pm_buy", "trader_buy", "both_buy_valid", "mismatch", "plan_invalid", "errors",
                            "incomplete", "pm_skipped"), 0)
    research = [said[r.run_id].get("rm_rating") for r in brief if r.run_id in said]
    for r in brief:
        if r.decision == "ERROR":
            counts["errors"] += 1
            continue
        views = said.get(r.run_id) or {}
        rating = views.get("pm_rating")
        pm = normalize_decision(rating, None) if rating else None
        trader = r.plan.action if r.plan is not None else None
        counts["pm_buy"] += pm == "BUY"
        counts["trader_buy"] += trader == "BUY"
        counts["both_buy_valid"] += pm == trader == "BUY" and r.plan_valid
        counts["plan_invalid"] += not r.plan_valid
        if views.get("pm_skipped") is True:  # nothing held, Trader HOLD: no PM by design (llm-cost R16)
            counts["pm_skipped"] += 1
        elif pm is None or trader is None:
            counts["incomplete"] += 1
        else:
            counts["mismatch"] += (pm == "BUY") != (trader == "BUY")
    return {"n": len(brief), "rm_buy": sum(r in ("Buy", "Overweight") for r in research) if any(research) else None,
            **counts,
            "unlinked": sum(1 for d in details if d.get("arm") == "brief" and str(d.get("run_id")) not in known),
            "feeds_only": len({r.ticker for r in scheduled} - {r.ticker for r in brief})}


def return_stats(returns: list[float]) -> dict:
    """Count, win rate, mean winner and mean of all for trade returns in %:
    no trade has null rates, losers only a rate of 0 and a null mean win."""
    wins = [x for x in returns if x > 0]
    return {"n": len(returns), "wins": len(wins),
            "win_rate_pct": round(100 * len(wins) / len(returns), 1) if returns else None,
            "mean_win_pct": round(statistics.fmean(wins), 2) if wins else None,
            "mean_return_pct": round(statistics.fmean(returns), 2) if returns else None}


def closed_paper(config: PipelineConfig, day: date) -> dict | None:
    """Gross returns of the paper trades the latest settlement up to ``day``
    recorded closed, one per entry order id, on the filled notional of the live
    entry of the run that submitted it (a same-day rerun that closed it shares
    the id and settles with the same ``paper``: a copy, not a trade); None when
    the ledger cannot be read. An exit of ``day`` itself is
    normally settled by the next slot, so it may be missing: readers must be
    told. Rows are cut at the day, not at ``settled_at``: settle
    stamps its start, before the refresh that writes the fills it reads."""
    from pipeline.execution_adapter import latest_live_states
    from webui.aggregates import latest_outcomes

    outcomes = _jsonl_rows(config.ledger_dir / "outcomes.jsonl")
    orders = _jsonl_rows(config.ledger_dir / "orders.jsonl")
    if outcomes is None or orders is None:
        return None

    def by_day(rows: list[dict], stamp: str) -> list[dict]:
        return [r for r in rows if (at := _ny_date(r.get(stamp))) is not None and at <= day]

    states = latest_live_states(by_day(orders, "written_at"))
    closed: dict[str, dict[str, dict]] = defaultdict(dict)  # entry id -> run_id -> its closed paper
    for run_id, outcome in latest_outcomes(by_day(outcomes, "settled_at")).items():
        paper = outcome.get("paper")
        if isinstance(paper, dict) and paper.get("closed") is True:
            # The entry's own id: its bracket legs are ``<entry id>-stop|-target``.
            closed[run_id.rsplit("-", 2)[0] + "-entry"][run_id] = paper
    returns, excluded = [], 0
    for entry_id, papers in closed.items():
        entry = states.get(entry_id) or {}
        submitted, latest = entry.get("submitted") or {}, entry.get("latest") or {}
        owned = papers.get(str(submitted.get("run_id"))) or {}  # never another run's copy
        values = (owned.get("realized_pnl"), latest.get("filled_avg_price"), latest.get("filled_qty"))
        if (not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)
                or values[1] <= 0 or values[2] <= 0):
            excluded += 1
            continue
        returns.append(100 * values[0] / (values[1] * values[2]))
    return {**return_stats(returns), "excluded": excluded}


def _error_kinds(config: PipelineConfig, day: date) -> dict[str, int]:
    from pipeline.llm_usage import error_kind

    rows = _jsonl_rows(config.state_dir / "llm_usage.jsonl") or []
    out: dict[str, int] = defaultdict(int)
    for r in rows:
        if r.get("date") == day.isoformat() and r.get("error"):
            out[error_kind(str(r["error"]))] += 1
    return dict(out)


#: A scoreboard-window name (not one of the day's, not a benchmark) that read
#: ``no-usable-close`` in each of this many previous reviews and again today is
#: no longer priced: APGE and NUVL (2026-11-10's pool) failed every review from
#: early December on, a daily ⚠ line and a review issue about nothing new.
UNPRICED_AFTER_REVIEWS = 3


def _previous_price_reads(config: PipelineConfig, day: date, count: int) -> list[dict]:
    """``price_reads`` of the latest ``count`` queued reviews before ``day``,
    newest first (a review without one reads as an empty dict)."""
    try:
        paths = sorted((config.state_dir / "daily_review").glob("*.queued.json"), reverse=True)
    except OSError:
        return []
    out: list[dict] = []
    for path in paths:
        try:
            reviewed = date.fromisoformat(path.name[: -len(".queued.json")])
        except ValueError:
            continue  # not a review's file
        if reviewed >= day:
            continue
        try:
            reads = (json.loads(path.read_text(encoding="utf-8")).get("facts") or {}).get("price_reads")
        except (OSError, ValueError, AttributeError):
            reads = None  # an unreadable review still counts: it vouches for nothing
        out.append(reads if isinstance(reads, dict) else {})
        if len(out) >= count:
            break
    return out


def split_unpriced(stats: dict, previous: list[dict], keep: set[str],
                   count: int = UNPRICED_AFTER_REVIEWS) -> None:
    """Move long-unpriced names out of ``failed`` into ``unpriced_tickers``
    (in place): read ``no-usable-close`` today and in each of the ``count``
    previous reviews (failed so, or already unpriced there), and not in
    ``keep`` (the benchmarks and the day's names, whose failure is always a
    fault). Fewer than ``count`` previous reviews: nothing moves."""
    failed = dict(stats.get("failed_tickers") or {})
    if len(previous) < count:
        return

    def dead_in(reads: dict, ticker: str) -> bool:
        return (ticker in (reads.get("unpriced_tickers") or [])
                or (reads.get("failed_tickers") or {}).get(ticker) == "no-usable-close")

    moved = sorted(t for t, why in failed.items()
                   if why == "no-usable-close" and t not in keep
                   and all(dead_in(reads, t) for reads in previous[:count]))
    if not moved:
        return
    stats["failed_tickers"] = {t: why for t, why in failed.items() if t not in moved}
    stats["failed"] = max(0, int(stats.get("failed") or 0) - len(moved))
    stats["unpriced_tickers"] = sorted(set(stats.get("unpriced_tickers") or []) | set(moved))


#: An exception class name, as the event log's ``detail`` starts with one.
_EXCEPTION_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")

#: Analysis-time OHLCV fallback events (specs/ohlcv-fallback.md "Event log"),
#: by the env var the analysis children read; unset = no fallback facts.
OHLCV_FALLBACK_LOG_ENV = "TRADINGAGENTS_OHLCV_FALLBACK_LOG"


def ohlcv_fallback_facts(day: date, path: str | None = None) -> dict | None:
    """The day's fallback outcomes from the event log: ``served`` and
    ``not_newer`` symbol lists, ``failed`` symbol -> the exception class of
    its latest failure (never the raw text). None when no log
    is configured or readable, or nothing was served, failed or not newer."""
    path = path if path is not None else os.environ.get(OHLCV_FALLBACK_LOG_ENV, "").strip()
    if not path:
        return None
    try:  # ~ expanded like the writer (tradingagents' stockstats_utils) does
        # A damaged byte (a child killed mid-write) costs its line, never the
        # append-only log's every later review.
        text = Path(path).expanduser().read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    served: dict[str, str] = {}  # symbol -> its latest served ts
    not_newer: set[str] = set()
    failed: dict[str, tuple[str, str]] = {}  # symbol -> (latest failed ts, detail)
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("date") != day.isoformat():
            continue
        symbol, outcome, ts = str(row.get("symbol") or ""), row.get("outcome"), str(row.get("ts") or "")
        if not symbol:
            continue
        if outcome == "served":
            served[symbol] = max(served.get(symbol, ""), ts)
        elif outcome == "not-newer":
            not_newer.add(symbol)
        elif outcome == "failed" and ts >= failed.get(symbol, ("", ""))[0]:
            # Only the exception class: the raw text can name a host
            # (data.alpaca.markets), which the review's own check rejects.
            kind = str(row.get("detail") or "").split(":", 1)[0].strip()
            failed[symbol] = (ts, kind if _EXCEPTION_NAME.fullmatch(kind) else "unknown")
    # A failure stays unless a later run of the day served the symbol
    # (ISO-8601 UTC stamps compare as text).
    failed_now = {s: detail for s, (ts, detail) in failed.items() if not (s in served and served[s] > ts)}
    if not (served or not_newer or failed_now):
        return None
    return {"served": sorted(served), "not_newer": sorted(not_newer - set(served)),
            "failed": dict(sorted(failed_now.items()))}


def benchmark_cache_dir(config: PipelineConfig) -> Path:
    """Where the US benchmark's last complete read is kept (R2)."""
    return config.state_dir / "daily_review" / "benchmark"


def history_prices(config: PipelineConfig, day: date, fetch=None, stats: dict | None = None, *,
                   secondary=None) -> dict:
    """Closes for the benchmarks, the day's names, then the scoreboard
    window's, newest day first (a spent budget skips the oldest). Only the
    benchmarks and the day's names get a late close filled from the quote.
    The US benchmark falls back to ``secondary`` — by default, for the
    default read only, Alpaca's split-only closes — and to its cache."""
    fill = set(BENCHMARKS.values()).union(*_day_tickers(config, day).values())
    first: list[str] = list(BENCHMARKS.values())
    for back in range(60):
        for _session, names in sorted(_day_tickers(config, day - timedelta(days=back)).items(), reverse=True):
            first += sorted(names)
    if secondary is None and fetch is None:
        secondary = _alpaca_split_closes
    prices = closes(set(first), fetch, first=first, stats=stats, day=day, fill=fill, secondary=secondary,
                    benchmark_cache=benchmark_cache_dir(config))
    # An older day's review never looks past its day: a scoreboard horizon
    # that closed only later is not yet closed.
    return {ticker: kept for ticker, series in prices.items() if (kept := [bar for bar in series if bar[0] <= day])}


def build_facts(config: PipelineConfig, day: date, *, prices: dict | None = None, broker=None,
                price_stats: dict | None = None) -> dict:
    """The day's structured facts for the review (specs/daily-review.md R2)."""
    from pipeline import research_digest as rd

    if prices is None:
        price_stats = {}
        prices = history_prices(config, day, stats=price_stats)
    facts: dict[str, Any] = {"date": day.isoformat()}
    if price_stats:
        keep = set(BENCHMARKS.values()).union(*_day_tickers(config, day).values())
        split_unpriced(price_stats, _previous_price_reads(config, day, UNPRICED_AFTER_REVIEWS), keep)
    if price_stats:  # a truncated or failed price read is a fact, not a quiet null
        facts["price_reads"] = {"skipped": price_stats.get("skipped", 0), "failed": price_stats.get("failed", 0),
                                "quote_filled": price_stats.get("quote_filled", 0),
                                "quote_filled_tickers": price_stats.get("quote_filled_tickers", []),
                                # which reads failed and why a missing close was not filled (diagnosis)
                                "failed_tickers": price_stats.get("failed_tickers", {}),
                                "unfilled": price_stats.get("unfilled", {})}
        for key in ("unpriced_tickers", "alpaca_tickers"):
            if price_stats.get(key):
                facts["price_reads"][key] = price_stats[key]
        if price_stats.get("benchmark"):  # a degraded SPY read: where it came from and up to when
            facts["price_reads"]["benchmark"] = price_stats["benchmark"]
    fallback = ohlcv_fallback_facts(day)
    if fallback is not None:
        facts["ohlcv_fallback"] = fallback
    try:
        from pipeline.config import core_analysis_sessions

        analysed = core_analysis_sessions()
    except ValueError:
        analysed = None
    for session in ("us", "cn"):
        names = _with_moves(_names(config, session, day), session, day, prices)
        try:
            macro = rd.macro_read(config, session, day)[0]
        except Exception as exc:  # a damaged macro brief costs only this line
            logger.warning("daily review: macro brief unreadable (%s)", type(exc).__name__)
            macro = "宏观简报无法读取"
        bench = day_change(prices.get(BENCHMARKS[session], []), day)
        facts[session] = {
            # By configuration (specs/llm-cost.md R6), not a fault: a session
            # whose core is not analysed lists its core names core-session-off.
            "core_analysed": None if analysed is None else session in analysed,
            "macro": macro,
            "benchmark_move_pct": None if bench is None else round(bench, 2),
            "names": names,
            "missed_moves": [{k: r[k] for k in ("ticker", "move_pct", "layer", "collect", "trigger")}
                             for r in names if r["decision"] is None and r["move_pct"] is not None
                             and abs(r["move_pct"]) >= MISSED_MOVE_PCT],
            "analysis_errors": sum(1 for r in names if r["decision"] == "ERROR"),
            "execute_outcomes": dict(sorted(_count(r["execute"] for r in names if r["execute"]).items())),
        }
        if no_slot := closed_day(session, day):  # only cn: the review runs on US trading days
            facts[session]["no_slot"] = no_slot
        if unread := gate_unread(config, session, day):
            facts[session]["gate_unread"] = unread
    kinds = _error_kinds(config, day)
    unrecorded = sum(facts[s]["analysis_errors"] for s in ("us", "cn")) - sum(kinds.values())
    if unrecorded > 0:  # a run refused before any LLM call (a 401) writes no usage row
        kinds["unrecorded"] = unrecorded
    facts["analysis_error_kinds"] = kinds
    if broker is not None:
        with contextlib.suppress(Exception):
            account = broker.account()
            acct = account.model_dump() if hasattr(account, "model_dump") else dict(account)
            facts["account"] = {k: acct.get(k) for k in ("equity", "last_equity", "cash", "buying_power")}
        with contextlib.suppress(Exception):
            facts["positions"] = [
                {k: (p.model_dump() if hasattr(p, "model_dump") else dict(p)).get(k)
                 for k in ("symbol", "qty", "avg_entry_price", "current_price", "unrealized_pl")}
                for p in broker.positions()]
        fills = _fills(broker, day)
        if fills is not None:
            kinds = _fill_kinds(broker, fills)
            facts["fills"] = [{**{k: f.get(k) for k in ("symbol", "side", "qty", "price", "transaction_time")},
                               "order_kind": kinds.get(str(f.get("order_id") or ""), "unknown")}
                              for f in fills if isinstance(f, dict)]
    for key, read in (("trader_pm_funnel", trader_pm_funnel), ("closed_paper", closed_paper)):
        try:
            facts[key] = read(config, day)
        except Exception as exc:  # a damaged ledger costs only this fact
            logger.warning("daily review: %s unavailable (%s)", key, type(exc).__name__)
            facts[key] = None
    facts["scoreboard"] = _scoreboard(config, day, prices)
    return facts


def _count(values) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for value in values:
        out[str(value)] += 1
    return out


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "issues": {"type": "array", "items": {"type": "object", "properties": {
            "title": {"type": "string"},
            "evidence": {"type": "string"},
            "severity": {"type": "string", "enum": list(SEVERITIES)}},
            "required": ["title", "evidence", "severity"], "additionalProperties": False}},
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "proposals": {"type": "array", "items": {"type": "object", "properties": {
            **{k: {"type": "string"} for k in ("change", "why", "evidence", "risk")}},
            "required": ["change", "why", "evidence", "risk"], "additionalProperties": False}},
        "watch": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "issues", "verdict", "proposals", "watch"],
    "additionalProperties": False,
}

#: The trading rules in force, for the review prompt (user decision
#: 2026-11-20: reviews kept proposing rules already live). Each entry is
#: (the code the pipeline emits, the rule in words); a test checks every code
#: still exists in the pipeline, so a retired rule cannot linger here.
RULES_IN_EFFECT = (
    ("mixed-brief", "简报方向为「分歧」时不开新仓、不加仓（只拦买入，分析照常；2026-11-18 起）"),
    ("below-entry-zone", "报价低于计划入场区间下沿 1% 以上时不买（跳空跌穿的计划作废）"),
    ("maintain", "已持仓且没有加仓意图时，BUY 只是更新看法，不下单"),
    ("stale-quote", "报价过期、不可交易、非交易日等行情守卫不通过时不下单"),
    ("below-threshold", "机会层股票催化剂分数低于 7 不分析"),
    ("core-unchanged", "核心股简报无变化、上次 HOLD、价格未大动时跳过；单日 ≥5% 或累计 ≥8% 的价格异动强制重新分析 ——"
                       "异动按上一交易日收盘判断，分析在开盘前完成，所以当天盘中的大涨大跌要到下一个时段才触发，这是预期行为"),
    ("core-session-off", "A股/港股核心股按配置不分析，A股/港股只研究不下单"),
    ("exchange-closed", "A股/港股时段里，所在交易所当天休市的股票不采集、不分析，另一地的照常"),
)
RULES_WITHOUT_CODE = (
    "每笔买入都是带止损和第一目标止盈的括号单，仓位按交易计划给出的账户风险比例（0.1%–2%）计算；",
    "持仓股自动并入核心层，每个时段都分析；简报偏空、分析出错、未分析或 PM 评级 Hold 且入场以来跑输 SPY 超过 3% 时，研究摘要发持仓提醒，是否卖出由人决定；",
    "盈亏比规则（第一目标不足 1R 不买）已于 2026-11-17 取消。",
)


def _post_catalyst_sessions(env) -> int:
    """The runner's post-catalyst follow-up setting as the analysis reads it
    (0 when off or junk)."""
    from pipeline.analysis_runner import POST_CATALYST_SESSIONS_ENV

    try:
        return max(0, int((env.get(POST_CATALYST_SESSIONS_ENV) or "0").strip() or 0))
    except ValueError:
        return 0


def rules_text(env=None) -> str:
    """The rules in force for the prompt; the below-threshold rule names its
    post-catalyst exception while that follow-up is on."""
    env = os.environ if env is None else env
    lines = [f"- {text}" for _code, text in RULES_IN_EFFECT]
    sessions = _post_catalyst_sessions(env)
    if sessions:
        lines.append(
            f"- 例外（事件后跟踪，2026-12-15 起）：机会层股票为催化剂分析过以后，催化剂窗口结束后 {sessions} 个交易日内，"
            "分数低于 7 也照常分析（只跑简报组，触发代码仍为 catalyst，研究摘要标「事件后跟踪」）——这是现行规则，不是违反门槛"
        )
    return "\n".join(lines + [f"- {text}" for text in RULES_WITHOUT_CODE])


REVIEW_PROMPT = """你是一个交易研究流水线的复盘员。下面是 {date} 这一天的结构化事实（JSON），
包括：美股（us）与 A股/港股（cn）每只股票的简报方向（impact: 偏多/偏空/中性/分歧）、催化剂分数、
评估结论、触发代码、分析结论（decision: BUY/SELL/HOLD/ERROR）、研究经理评级 rm_rating 与 PM 评级 pm_rating
（空仓且 Trader 建议 HOLD 时，风险辩论和 PM 按设计不运行，pm_rating 为 null，不是遗漏）、执行结果、
当天涨跌（move_pct）和相对基准的超额（excess_pct；为 null 表示没有读到行情，不是零——
price_reads 记录行情读取被跳过（skipped，时间预算用完）和失败（failed）的股票数，大于 0 时相关统计不完整，要在总结里说明；
quote_filled 是 Yahoo 日线尚未更新、用收盘后实时报价补上当天收盘的股票数，属正常情况；
fills 每笔带 order_kind：entry 为入场，stop 为止损单成交，target 为止盈单成交，close 为分析给出的卖出，
other 为其他来源（如人工），unknown 为查不到；止损和止盈是计划内的成交，不是异常；
failed_tickers / unfilled 列出读取失败和未能补价的股票及原因，提到行情缺失时引用它们；
unpriced_tickers 是连续多次复盘都读不到任何行情的历史名单股票（多半已退市或被收购），不算读取失败，不要当作问题报告；
alpaca_tickers 是 Yahoo 收盘价不全、整段改用 Alpaca 收盘价的美股：换来源不是问题，仍缺的收盘以 unfilled 为准；
benchmark 只在基准 SPY 不是 Yahoo 第一次读取就完整拿到时出现：source 为 yahoo（重读后拿到）、alpaca（Alpaca SIP 日线，
只做拆股调整，与 Yahoo 口径一致）、cache（本地缓存的此前完整行情）或 null（都不可用），through 为最新一个收盘日，
problem 为仍未解决的缺口，not_used 为没有采用的来源及原因；需要 through 之后或 problem 所指缺失交易日的 SPY 收盘的涨跌、超额和滚动统计是缺失（null），不是零，提到时要说明；
ohlcv_fallback 是当天股票池技术门、简报价格表和分析遇到 Yahoo 日线不完整、改读 Alpaca 日线的记录：served 为已补上，
not_newer 为 Alpaca 也没有更新的数据（沿用 Yahoo），failed 为补数失败：该股当天可能没有价格表，
分析过的也可能出错或用了旧价（没有分析的股票不要说成分析有误），只有 failed 需要当作问题；
gate_unread 只在有时出现：当天股票池技术门没读到完整日线、因此没有结论的股票及原因（提名的股票当天最多进观察名单），
需要当作问题，即使之后的读取已补上（served）；
A股/港股的基准（510300.SS、2800.HK）的 unfilled 原因是 no-session，或 quote-trade-date 且日期早于当天的，
多半是该市场当天休市，同市场个股的同类原因随之视为休市；基准正常时个股的这类原因多半是停牌或缺数据；
美股（复盘只在美股交易日运行）出现这类原因则是数据故障；previous-close-missing 表示当天收盘有但前一日收盘缺失，涨跌算不出）；
core_analysed 为 false 的市场按配置只做催化剂触发的研究，核心股不采集、不分析
（trigger 为 core-session-off），这是有意设计，不要当作问题或遗漏报告；
no_slot 只在 cn 当天没有时段时出现（内地和香港的交易所都休市），这时没有宏观简报、个股和分析是正常的，不是遗漏；
brief_used 不为空表示分析用的是那一天的旧简报（当天简报缺失时按合约沿用前一天的）；
未分析却大幅波动的股票（missed_moves）；宏观判断；分析出错的原因分类（unrecorded 表示出错但没有留下用量记录、原因未知，常见于调用前就被拒，如认证失败）；账户、持仓与成交；
以及最近 {sessions} 个交易日的滚动统计（scoreboard 里的 horizons：决策后 1d/3d/5d 个交易日相对基准的超额收益，
按分析结论 decision、简报方向 impact、研究经理评级 rm_rating（2026-12-28 起才有记录）、PM 评级 pm_rating 分组；每组有样本数 n、平均 mean_excess_pct、
中位数 median_excess_pct、截尾均值 trimmed_mean_excess_pct（两端各去掉 10% 的样本，不足 10 个时不去）
和不同股票数 tickers（同一只股票连续多天的样本相互重叠）；尚未走完的区间不计入）。

下面三组数字含义不同，不得混用或互相推算：
- scoreboard 只衡量方向判断：从决策前一日收盘起算（含隔夜跳空，当时还不能成交），简报组与 feeds 组混在一起，
  不是交易盈亏，不要把它说成胜率或交易收益；
- trader_pm_funnel 是今天美股定时简报组的决策（n 只，不含手动运行）：rm_buy 为研究经理评级看多（Buy 或 Overweight；
  null 为没有记录），pm_buy 为 PM 原始评级看多（同前），pm_skipped 为空仓且 Trader 建议 HOLD、按设计没有运行 PM 的股票数，
  trader_buy 为 Trader 计划是 BUY，both_buy_valid 为双方都是 BUY 且计划有效（还没经过简报评估、行情和风控闸门，不等于下单），
  mismatch 为只有一方是 BUY，plan_invalid 为计划无效，errors 为分析出错，incomplete 为评级或计划没有记录，
  unlinked 为有决策事件但台账没有对应行，feeds_only 为只跑了 feeds 组的股票数（不计入前面各项）；
- closed_paper 是截至最近一次结算记为已平仓的纸面交易，不是截至今天收盘：结算在每个时段开始时进行，今天盘中平仓的交易
  通常要到下一个时段才计入，可能不在其中（n 为 0 时也一样），今天的平仓看 fills 里 order_kind 为 stop、target、close 的成交；
  win_rate_pct 为毛胜率，mean_win_pct 为盈利单的平均收益率，
  mean_return_pct 为全部已平仓交易的平均收益率，都按入场成交金额计算、未扣费用；excluded 为缺少入场成交、没有计入的笔数。
  n 为 0 表示还没有数据，不是胜率 0；wins 为 0 而 n 大于 0 才是胜率 0。谈交易胜率和盈利单收益时只能引用这一组。
trader_pm_funnel 或 closed_paper 为 null 表示台账没有读到。
positions 为空列表表示当前空仓：这时不要提出只影响持仓提醒的优化，它不会改变新交易的胜率；没有 positions 字段表示持仓没有读到，不等于空仓。

请用中文复盘：
1. summary：两三句话总结今天的操作和结果。
2. issues：今天暴露的问题，每条给出事实依据（引用具体股票和数字）和严重程度。没有问题就留空，不要编造。
3. verdict：策略是否需要优化——"需要优化"、"继续观察"或"暂不调整"。
4. proposals：如果需要优化，给出具体改动（改什么规则或阈值）、理由、依据（必须引用样本数和数字）、风险。
   样本数少于 10 的规律不足以支撑策略改动，只能列入 watch。
   判断规律以 3d/5d 为准：1d 只反映一天的行情（板块普涨普跌时尤其失真），1d 与 3d/5d 方向相反时，
   不得据 1d 提出策略改动；引用滚动统计时写明区间（如"5d n=15 平均 -8.55%"）。
   依据还必须同时引用中位数和截尾均值：平均值可能被少数极端样本左右（如一只股票单日暴跌 75% 进了好几行样本）。
   组间差异在中位数或截尾均值上方向相反或基本消失时，不得据此提出策略改动，只能列入 watch；
   样本集中在少数股票（tickers 远小于 n）时，要在风险里说明。
5. watch：需要继续积累数据观察的现象。

规则：只使用下面的事实，不要搜索、不要引用外部信息、不要编造任何数字；数字写阿拉伯数字；
不要写网址、域名或任何 HTML/标记标签（比较可以写"大于/小于"或 >、<）；
引用事实里的字段时只写字段名本身（如 failed、horizons），不要用点号把几个字段名连起来：
点号后面接英文字母的写法会被当成域名，整条复盘作废（A股/港股代码如 510300.SS 不受影响）；
每段文字不超过 {max_chars} 字，问题最多 {max_issues} 条、建议最多 {max_proposals} 条、观察最多 {max_watch} 条。
你只提建议，任何改动都由人决定。

influencer_shadow 是博主视频标题观点的影子评估（只记录、不参与任何交易规则）：按发布时间之后的第一个收盘价起算，
1d/3d/5d 的 hit_rate 和 mean_signed_pct 是「跟着他做」的结果，反着做就是符号相反；样本少于 10 只能列入 watch，
不要据此提出交易规则改动。

当前已生效的交易规则如下。不要把已经生效的规则当作新建议提出；
如果数据显示某条规则该调整，请明确指出是哪一条以及依据：
{rules}

{facts}"""


def _run_review(prompt: str, timeout_s: float = REVIEW_TIMEOUT_S) -> dict:
    """One hermetic call on the evaluator's model, schema-bound JSON. A call
    that used a web tool is rejected: the review is the facts' alone."""
    from pipeline.claude_cli import (
        EnvelopeError,
        _web_search_requests,
        call_env,
        claude_command,
        parse_envelope,
        record_failed_call,
        record_usage,
        timeout_stdout,
    )

    config = load_config()
    model, effort = config.claude_eval_model, config.claude_eval_effort
    command = claude_command(model, effort, "--json-schema", json.dumps(REVIEW_SCHEMA), role="eval")
    try:
        proc = subprocess.run(command, input=prompt, capture_output=True, text=True,
                              timeout=timeout_s, env=call_env(command))
    except subprocess.TimeoutExpired as exc:
        record_failed_call("daily_review", model, effort, timeout_stdout(exc))
        raise
    if proc.returncode != 0:
        record_failed_call("daily_review", model, effort, proc.stdout)
        raise RuntimeError(f"review call failed (exit {proc.returncode})")
    try:
        envelope = parse_envelope(proc.stdout)
    except EnvelopeError:
        record_failed_call("daily_review", model, effort, proc.stdout)
        raise
    output = envelope.get("structured_output")
    record_usage("daily_review", model, effort, envelope, outcome="ok" if isinstance(output, dict) else "error")
    if not isinstance(output, dict):
        raise RuntimeError("review call returned no structured output")
    calls = envelope.get("_tool_calls") if isinstance(envelope.get("_tool_calls"), dict) else {}
    if (any(calls.get(field) for field in ("web_search_queries", "web_fetch_urls", "web_fetch_requests"))
            or _web_search_requests(envelope) > 0):
        raise RuntimeError("review call used web tools")
    return output


class ReviewRejected(ValueError):
    """A review that failed checked_review; its message is the rule's own
    fixed text, never the model's, so it is safe to log."""


def checked_review(review: object) -> dict:
    """The review if every field has its schema shape and no text carries a
    link or markup; raises otherwise (the caller falls back to the facts).
    An over-long field or list is cut to its bound, never a reason to drop
    the review (2026-11-18 lost one that way)."""
    from pipeline.research_digest import _DOMAIN, _SYMBOL

    def text(value: object) -> str:
        if not isinstance(value, str) or _UNSAFE_TEXT.search(value):
            raise ReviewRejected("a review field is not plain text")
        if any(not _SYMBOL.fullmatch(token) for token in _DOMAIN.findall(value)):
            raise ReviewRejected("a review field carries a host")
        value = value.strip()
        # Over-long is a size problem, not a safety one: cut it, keep the review.
        return value if len(value) <= MAX_FIELD_CHARS else value[:MAX_FIELD_CHARS - 1] + "…"

    if not isinstance(review, dict) or review.get("verdict") not in VERDICTS:
        raise ReviewRejected("verdict outside the schema")
    issues, proposals, watch = review.get("issues"), review.get("proposals"), review.get("watch")
    if not all(isinstance(v, list) for v in (issues, proposals, watch)):
        raise ReviewRejected("a review list is not a list")
    issues, proposals, watch = (issues[:MAX_ITEMS["issues"]], proposals[:MAX_ITEMS["proposals"]],
                                watch[:MAX_ITEMS["watch"]])  # over-long lists are cut, not rejected
    for issue in issues:
        if not isinstance(issue, dict) or issue.get("severity") not in SEVERITIES:
            raise ReviewRejected("an issue is malformed")
    return {
        "summary": text(review.get("summary")), "verdict": review["verdict"],
        "issues": [{"title": text(i.get("title")), "evidence": text(i.get("evidence")), "severity": i["severity"]}
                   for i in issues],
        "proposals": [{k: text((p if isinstance(p, dict) else {}).get(k)) for k in ("change", "why", "evidence", "risk")}
                      for p in proposals],
        "watch": [text(w) for w in watch],
    }


def reviewed(call, prompt: str, clock=None) -> dict:
    """The checked review of ``call(prompt, timeout_s=…)``. A review the check
    rejects gets one retry, its prompt told which rule failed, within what is
    left of REVIEW_TIMEOUT_S (none under REVIEW_RETRY_MIN_S): a call's output
    varies, and 2026-11-27's was dropped for writing ``us.macro``. Any other
    failure (timeout, envelope, web tools) is not retried."""
    import time as _time

    clock = clock or _time.monotonic
    deadline = clock() + REVIEW_TIMEOUT_S
    try:
        return checked_review(call(prompt, timeout_s=REVIEW_TIMEOUT_S))
    except ReviewRejected as exc:
        left = deadline - clock()
        if left < REVIEW_RETRY_MIN_S:
            raise
        logger.warning("daily review: rejected (%s) — retrying once", exc)
        return checked_review(call(prompt + REVIEW_RETRY_NOTE.format(reason=exc), timeout_s=left))


#: Ends the closed-trades line, with no trade counted too: an exit is recorded
#: by the next slot's settlement, after the review of its own day.
SETTLEMENT_NOTE = "截至最近一次结算，今天的平仓可能尚未计入"


def _trade_lines(facts: dict) -> list[str]:
    """The Trader / PM funnel and the closed paper trades, one line each."""
    lines = []
    if "trader_pm_funnel" in facts:
        f = facts["trader_pm_funnel"]
        lines.append("今日 Trader/PM：决策台账没有读到" if f is None else (
            f"今日 Trader/PM（美股定时简报组 {f['n']} 只）："
            + (f"研究经理看多 {f['rm_buy']}｜" if f["rm_buy"] is not None else "")
            + f"PM 看多 {f['pm_buy']}｜Trader BUY {f['trader_buy']}"
            f"｜双方 BUY 且计划有效 {f['both_buy_valid']}（未过闸门）｜不一致 {f['mismatch']}"
            f"｜计划无效 {f['plan_invalid']}｜出错 {f['errors']}"
            + (f"｜空仓且不进场，未跑 PM {f['pm_skipped']}" if f["pm_skipped"] else "")
            + (f"｜记录不全 {f['incomplete'] + f['unlinked']}" if f["incomplete"] + f["unlinked"] else "")
            + (f"；另有仅 feeds 组 {f['feeds_only']} 只" if f["feeds_only"] else "")))
    if "closed_paper" in facts:
        p = facts["closed_paper"]
        if p is None:
            text = "台账没有读到"
        elif not p["n"]:
            text = "暂无可统计的交易（不是胜率 0）"
        else:
            winner = "无盈利单" if p["mean_win_pct"] is None else f"盈利单平均 {p['mean_win_pct']:+.2f}%"
            text = (f"{p['n']} 笔｜毛胜率 {p['win_rate_pct']:.1f}%（{p['wins']}/{p['n']}）｜{winner}"
                    f"｜全部平均 {p['mean_return_pct']:+.2f}%（按入场成交额，未扣费用）")
        lines.append("已平仓纸面交易：" + text
                     + (f"；{p['excluded']} 笔缺入场成交，未计入" if p and p["excluded"] else "")
                     + ("" if p is None else "；" + SETTLEMENT_NOTE))
    return lines


_BENCHMARK_SOURCE = {"yahoo": "Yahoo", "alpaca": "Alpaca SIP 日线（仅拆股调整，与 Yahoo 口径一致）",
                     "cache": "本地缓存的此前完整行情"}


def benchmark_line(ticker: str, read: dict) -> str:
    """The message line of a degraded benchmark read (R2): ℹ️ when a Yahoo
    retry alone served it, else ⚠️."""
    if not isinstance(read, dict):
        return f"⚠️ 基准 {ticker} 行情来源不明"
    tried = "、".join(f"{source}（{why}）" for source, why in (read.get("not_used") or {}).items())
    source = read.get("source")
    if source is None:
        return f"⚠️ 基准 {ticker} 所有来源都不可用" + (f"：{tried}" if tried else "") + "，当天超额与滚动统计缺失"
    text = f"基准 {ticker} 行情来自{_BENCHMARK_SOURCE.get(source, str(source))}"
    if source == "yahoo" and int(read.get("yahoo_attempts") or 1) > 1:
        text += f"（第 {read['yahoo_attempts']} 次读取）"
    if source == "cache" and read.get("cached_at"):
        text += f"（写于 {str(read['cached_at'])[:16].replace('T', ' ')} UTC）"
    text += f"，收盘截至 {read.get('through') or '无'}"
    if tried:
        text += f"；未用：{tried}"
    if read.get("problem"):
        text += f"；仍不完整：{read['problem']}，需要缺失收盘的涨跌与超额为空"
    return ("ℹ️ " if source == "yahoo" and not read.get("problem") else "⚠️ ") + text


def render(day: date, facts: dict, review: dict | None) -> str:
    """The Lark message (and the archived markdown body)."""
    lines = [f"🧭 每日复盘 · {day.isoformat()}"]
    account = facts.get("account") or {}
    try:
        equity, last = float(account.get("equity")), float(account.get("last_equity"))
        lines.append(f"账户：权益 ${equity:,.2f}（今日 {equity - last:+,.2f}）｜持仓 {len(facts.get('positions') or [])} 只"
                     f"｜成交 {len(facts.get('fills') or [])} 笔")
    except (TypeError, ValueError):
        pass
    us = facts.get("us") or {}
    if us.get("benchmark_move_pct") is not None:
        lines.append(f"大盘：SPY {us['benchmark_move_pct']:+.2f}%")
    lines += _trade_lines(facts)
    reads = facts.get("price_reads") or {}
    def names(found: dict) -> str:
        shown = "、".join(f"{t}（{why}）" for t, why in list(found.items())[:5])
        return shown + (f" 等 {len(found)} 只" if len(found) > 5 else "")

    if reads.get("skipped") or reads.get("failed"):
        lines.append(f"⚠️ 行情读取不完整：跳过 {reads.get('skipped', 0)} 只、失败 {reads.get('failed', 0)} 只，相关涨跌与统计缺失"
                     + (f"；失败：{names(reads['failed_tickers'])}" if reads.get("failed_tickers") else ""))
    for ticker, read in sorted((reads.get("benchmark") or {}).items()):
        lines.append(benchmark_line(ticker, read))
    fallback = facts.get("ohlcv_fallback") or {}
    if fallback.get("served") or fallback.get("failed"):
        parts = []
        if fallback.get("served"):
            parts.append("Alpaca 补了 " + "、".join(fallback["served"]))
        if fallback.get("failed"):
            parts.append("补数失败：" + "、".join(f"{t}（{why.split(':')[0] or '原因未知'}）"
                                              for t, why in fallback["failed"].items()))
        lines.append(("⚠️ " if fallback.get("failed") else "") + "行情兜底：" + "；".join(parts))
    if unread := {t: why for s in ("us", "cn") for t, why in ((facts.get(s) or {}).get("gate_unread") or {}).items()}:
        lines.append(f"⚠️ 股票池技术门没有结论（日线没读全）：{names(unread)}")
    unfilled = reads.get("unfilled") or {}
    # The quote's last trade on an earlier day: that market most likely did
    # not trade (a holiday) — a note, not a data fault.
    # Only an Asian market can be closed on a reviewed day (the review runs on
    # US trading days), and only when its benchmark shows the same gap: a US
    # name, or one name of a market that traded (a suspension), stays a fault.
    def no_day(why: object) -> bool:
        return why == "no-session" or (str(why).startswith("quote-trade-date:")
                                       and str(why).split(":", 1)[1] < str(facts.get("date")))

    shut = {_market(b) for b in (BENCHMARKS["cn"], BENCHMARKS["hk"]) if no_day(unfilled.get(b))}
    closed = {t: why for t, why in unfilled.items() if _market(t) in shut and no_day(why)}
    faults = {t: why for t, why in unfilled.items() if t not in closed}
    if faults:
        lines.append(f"⚠️ 当天收盘或涨跌缺失：{names(faults)}")
    if closed:
        lines.append(f"ℹ️ 可能休市（报价停在前一交易日）：{names(closed)}")
    if review is None:
        lines.append("复盘模型不可用，以下为当天事实：")
        for session, label in (("us", "美股"), ("cn", "A股/港股")):
            block = facts.get(session) or {}
            missed = ", ".join(f"{r['ticker']} {r['move_pct']:+.1f}%" for r in block.get("missed_moves") or [])
            lines.append(f"• {label}：分析出错 {block.get('analysis_errors', 0)} 次"
                         + (f"；未分析但大幅波动：{missed}" if missed else ""))
        if facts.get("error"):
            lines.append(f"• 事实整理失败：{facts['error']}")
        return "\n".join(lines)
    lines += ["", f"总结：{review['summary']}"]
    if review["issues"]:
        lines += ["", "问题："] + [f"• [{i['severity']}] {i['title']} — {i['evidence']}" for i in review["issues"]]
    lines += ["", f"策略：{review['verdict']}"]
    for p in review["proposals"]:
        lines.append(f"• 建议：{p['change']}\n  理由：{p['why']}\n  依据：{p['evidence']}\n  风险：{p['risk']}")
    if review["watch"]:
        lines += ["", "继续观察："] + [f"• {w}" for w in review["watch"]]
    lines += ["", "（复盘只提建议，策略改动需你确认）"]
    return "\n".join(lines)


def review_day(config: PipelineConfig, day: date, *, broker=None, send=None, runner=None,
               return_archived: bool = False):
    """Facts, review, deliver, archive; returns the text. Every step but the
    send is guarded: whatever fails, the day's message is still queued. The
    review as queued is kept in state first, so a retry (the archive failed)
    re-queues and archives that text — no second model call."""
    from pipeline import trade_notify

    prices: dict = {}
    price_stats: dict = {}  # the price read's own counts: they outlive a failed facts build
    saved = _load_queued(config, day)
    if saved is not None:
        facts, review, text = saved["facts"], saved["review"], saved["text"]
    else:
        try:
            prices = history_prices(config, day, stats=price_stats)
            facts = build_facts(config, day, prices=prices, broker=broker, price_stats=price_stats)
        except Exception as exc:
            logger.warning("daily review: facts failed (%s)", type(exc).__name__)
            facts = {"date": day.isoformat(), "error": type(exc).__name__}
        if "error" not in facts:
            try:  # shadow-only influencer calls (specs/influencer-signals.md): never a rule
                from pipeline import influencer_calls

                influencer_calls.refresh(config)
                influencer_calls.evaluate(config)
                facts["influencer_shadow"] = influencer_calls.shadow_summary(config)
            except Exception as exc:
                logger.warning("daily review: influencer calls skipped (%s)", type(exc).__name__)
        review = None
        if "error" not in facts:
            try:
                review = reviewed(runner or _run_review, REVIEW_PROMPT.format(
                    date=day.isoformat(), sessions=facts["scoreboard"]["sessions"], max_chars=MAX_FIELD_CHARS,
                    max_issues=MAX_ITEMS["issues"], max_proposals=MAX_ITEMS["proposals"],
                    max_watch=MAX_ITEMS["watch"], rules=rules_text(),
                    facts=json.dumps(facts, ensure_ascii=False, default=str)))
            except Exception as exc:
                # Only a check's own message is logged (it names the failed rule);
                # any other error — an envelope's text included — logs its class.
                reason = str(exc) if isinstance(exc, ReviewRejected) else type(exc).__name__
                logger.warning("daily review: model unavailable (%s) — facts only", reason)
        text = render(day, facts, review)
        if len(text) > MAX_MESSAGE_CHARS:  # a backstop: the facts, never a body the webhook may refuse
            logger.warning("daily review: message too long (%d chars) — facts only", len(text))
            review, text = None, render(day, facts, None)[:MAX_MESSAGE_CHARS]
        try:
            path = _queued_path(config, day)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(path, json.dumps({"facts": facts, "review": review, "text": text}, ensure_ascii=False,
                                          default=str))
        except OSError as exc:
            logger.warning("daily review: queued review not kept (%s)", type(exc).__name__)
    if send is not None:
        trade_notify.enqueue(config.state_dir, f"review:{day.isoformat()}", text, send)
    archived = False
    try:  # after the model call, so its usage row is in the day's archive
        counts = archive_day(config, day, broker=broker, prices=prices or None,
                             quote_filled=price_stats.get("quote_filled_tickers"))
        root = archive_root(config) / "reviews" / day.isoformat()
        root.mkdir(parents=True, exist_ok=True)
        atomic_write(root / "review.md", text + "\n")
        atomic_write(root / "review.json", json.dumps({"facts": facts, "review": review}, ensure_ascii=False,
                                                       default=str, indent=1))
        archived = not counts.get("error")
    except Exception as exc:
        logger.warning("daily review: archive failed (%s) — retried by the next watchdog run", type(exc).__name__)
    return text if not return_archived else (text, archived)


# ---------------------------------------------------------------------------
# R3 — schedule (the hourly watchdog)
# ---------------------------------------------------------------------------


def _queued_path(config: PipelineConfig, day: date) -> Path:
    return config.state_dir / "daily_review" / f"{day.isoformat()}.queued.json"


def _load_queued(config: PipelineConfig, day: date) -> dict | None:
    try:
        saved = json.loads(_queued_path(config, day).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(saved, dict) and isinstance(saved.get("text"), str) and isinstance(saved.get("facts"), dict):
        return saved
    return None


def _marks(config: PipelineConfig, day: date) -> tuple[Path, Path]:
    base = config.state_dir / "daily_review"
    return base / f"{day.isoformat()}.started", base / f"{day.isoformat()}.done"


#: A day left undone (the host off all evening, the drive missing past
#: midnight) is still picked up this many days later — Monday reaches Friday.
#: A holiday weekend is longer: the last session before today always is.
LOOKBACK_DAYS = 3


def due(config: PipelineConfig, now: datetime) -> date | None:
    """The oldest New York date whose review is due now, else None: a
    weekday since LOOKBACK_DAYS ago or, if that is earlier, since the last
    NYSE session before today (today only past REVIEW_AFTER) with a us
    funnel snapshot — on a NYSE holiday, which has no us slot, the cn one is
    enough: that day is only archived — not done, and not started within
    STUCK_AFTER."""
    from pipeline.funnel import snapshot_path

    local = now.astimezone(NY)
    last_session = market_calendar().last_nyse_session(local.date() - timedelta(days=1))
    for back in range(max(LOOKBACK_DAYS, (local.date() - last_session).days), -1, -1):
        day = local.date() - timedelta(days=back)
        if day.weekday() >= 5 or (back == 0 and local.time() < REVIEW_AFTER):
            continue
        sessions = ("us",) if closed_day("us", day) is None else ("us", "cn")
        if not any(snapshot_path(config.state_dir, session, day).exists() for session in sessions):
            continue
        started, done = _marks(config, day)
        if done.exists():
            continue
        if started.exists():
            try:
                at = datetime.fromisoformat(started.read_text(encoding="utf-8").strip())
            except ValueError:
                at = now - STUCK_AFTER
            if now - at < STUCK_AFTER:
                continue
        return day
    return None


def maybe_start(config: PipelineConfig, now: datetime, *, runner=None) -> bool:
    """The watchdog's share: run the due review inline (well inside the
    watchdog task's limit), with started/done marks. Returns whether it ran."""
    day = due(config, now)
    if day is None:
        return False
    started, _done = _marks(config, day)
    started.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(started, now.astimezone(timezone.utc).isoformat())
    (runner or run)(config, day)
    return True


def run(config: PipelineConfig, day: date) -> int:
    """Review ``day`` and deliver it. The done mark is written once the
    message is queued (or no trades channel exists) and the archive was
    written; an unwritable archive leaves the day for the stuck retry. A
    market holiday (a regular NYSE one, or any closed day of the broker's
    calendar) is archived, never reviewed."""
    from pipeline import trade_notify
    from pipeline.trade_monitor import make_trades_sender

    broker = None  # read-only: the calendar for any day, the snapshot only for today
    with contextlib.suppress(Exception):
        broker = trade_notify.AlpacaReadOnly(*trade_notify.alpaca_keys())
    _started, done = _marks(config, day)
    trading = closed_day("us", day) is None
    if trading and broker is not None:
        try:
            trading = broker.is_trading_day(day)
        except Exception as exc:  # no broker calendar: the regular one stands
            logger.warning("daily review: calendar unavailable (%s)", type(exc).__name__)
    if not trading:
        logger.info("daily review: %s is a market holiday — archived, not reviewed", day)
        if archive_day(config, day).get("error"):
            return 1
        done.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(done, datetime.now(timezone.utc).isoformat())
        return 0
    send = make_trades_sender(config) if config.notifications_enabled else None
    if send is None and config.notifications_enabled:
        logger.warning("daily review: no trades webhook configured — the review is archived, not sent")
    _text, archived = review_day(config, day, broker=broker if day == datetime.now(NY).date() else None,
                                 send=send, return_archived=True)
    if not archived:
        # The message is queued (key review:<day>, never resent); the archive
        # is retried by the next watchdog run after STUCK_AFTER.
        return 1
    done.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(done, datetime.now(timezone.utc).isoformat())
    return 0


def main(argv: list[str] | None = None) -> int:
    from pipeline.orchestrator import _load_repo_dotenv

    _load_repo_dotenv()  # like every job: the webhook, keys and routing live in .env
    parser = argparse.ArgumentParser(prog="python -m pipeline.daily_review", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    one = sub.add_parser("run", help="archive and review one US trading date, then send the review")
    one.add_argument("--date", type=date.fromisoformat, required=True)
    back = sub.add_parser("archive", help="archive past dates (no review, no message)")
    back.add_argument("--since", type=date.fromisoformat, required=True)
    back.add_argument("--until", type=date.fromisoformat, default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config = load_config()
    if args.cmd == "run":
        return run(config, args.date)
    d, until = args.since, args.until or datetime.now(NY).date()
    while d <= until:
        if d.weekday() < 5:
            counts = archive_day(config, d)
            print(d.isoformat(), {k: v for k, v in sorted(counts.items()) if not k.endswith(":missing")})
        d += timedelta(days=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())

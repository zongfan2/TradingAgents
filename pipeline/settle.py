"""Settle step — slot step 0: adapter-refresh trigger + outcome backfill.

Spec: specs/orchestrator.md "Settle step (0)" + the outcomes schema in
specs/trade-plan-ledger-contract.md. The settle step **never talks to the
broker itself**: it first invokes ``execution_adapter refresh`` as a
subprocess (the adapter is the system's sole broker gateway), and an absent
or failing adapter degrades to a warning — outcome computation always
proceeds.

Outcome rules implemented here (ledger contract, verbatim):

- **Return anchor (no lookahead, no off-by-one)**: ``d0`` = the first
  regular-session close at or after ``decided_at`` on the ticker's own price
  calendar — a date with a bar means it traded (no holiday tables) — and a
  bar whose close instant is still in the future of the injectable clock is
  never used. ``returns.dh`` = close(d0 + h trading days) / close(d0) − 1,
  null until computable; the benchmark is computed identically on the
  benchmark's own bar calendar. The benchmark resolves per exchange suffix
  via :data:`BENCHMARK_MAP` — a verbatim mirror of ``tradingagents``'
  ``benchmark_map`` (reimplemented because pipeline components never import
  the heavy package at module scope; parity is pinned by a test).
- **Plan replay** (BUY with ``plan_valid`` only; SELL/HOLD/invalid ⇒ null) on
  daily OHLC bars **strictly after** ``decided_at`` — a bar qualifies only
  when its session *open* is at/after the decision, so the decision day's bar
  replays only for pre-open decisions (while the same day's close can still
  anchor the returns): ``entry_hit`` = low ≤ ``entry_zone[1]`` within
  ``horizon_days`` of the anchor; then first-touch ordering of ``stop`` vs
  ``targets[0]`` on the bars after the entry bar; both touched in one bar ⇒
  ``ambiguous`` (excluded from R:R). ``realized_rr`` = (exit − entry) /
  (entry − stop) with entry = ``entry_zone[1]`` and exit = the first-touched
  level.
- **Execution replay** (same rows as the plan replay): the order the
  execution adapter places — a limit at ``entry_zone[1]`` for the first
  eligible session only (the stale-entry cancel takes it after one trading
  day), skipped when that session opens more than S8a's tolerance below
  ``entry_zone[0]``, filled at the lower of the open and the limit, the
  bracket live from the fill: a gap through a level exits at the open, both
  levels inside one bar after the fill is ``ambiguous``. ``realized_rr`` =
  (exit − fill) / (``entry_zone[1]`` − stop), the sizing's risk unit.
- **Split scale**: both replays compare the plan's levels — prices of the
  decision day — with split-adjusted bars, so the levels are divided by the
  ratio of every split taking effect after the decision (2026-11-20: SNDK's
  8:1 split turned a +1.44 R target into a −1.0 R stop). An unreadable split
  history, or an entry mid still more than :data:`SCALE_TOLERANCE` off the
  last close before the decision, computes no replay that run (a stored one
  is kept) — never a replay on prices of another scale. A replay stored
  unscaled before this rule is corrected by the usual merge when its
  recompute ranks at least as high (the 2026-11-28 ledger's only one,
  SNDK 10-26, does). The replays run on split-only
  OHLC, the returns on the dividend-adjusted close.
- **Paper block** from the ``orders.jsonl`` join (latest ``written_at`` per
  ``client_order_id``, live rows only): realized paper P&L over the fills of
  the entry's own bracket legs and filled closes, matched against the
  RECORD's own filled entry — the contract entry id is
  ``<date>-<session>-<ticker>-entry`` (entries are never re-submitted; a
  re-entry is a new date), so a later round trip on the same ticker never
  rewrites an older run's P&L, and the close window is bounded by the
  ticker's next filled entry. Null when the run never executed live or no
  realized P&L is computable yet.
- One :class:`OutcomeRecord` per ``run_id`` via ``locked_append`` — the
  current record is the one with the greatest ``settled_at``. A re-run
  appends only when something new became computable (idempotent otherwise),
  and a transient bars-fetch failure can never regress an already-settled
  horizon: computed nulls merge with, never overwrite, the stored record.

The clock, the daily-bars fetcher (default: yfinance), and the refresh
subprocess runner are all injectable so tests run fully offline.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from pipeline.common import (
    SESSION_TZ,
    SESSIONS,
    append_log_line,
    locked_append,
    session_date,
    to_utc_iso,
)
from pipeline.config import PipelineConfig, load_config
from pipeline.contracts.ledger import (
    BRACKET_LEGS,
    DecisionRecord,
    ExecutionReplay,
    HorizonReturns,
    OutcomeRecord,
    PaperOutcome,
    PlanReplay,
    TradePlan,
)

# Ledger IO is shared with the adapter module (reading only — importing it
# constructs no broker client; alpaca-py stays a lazy import over there).
from pipeline.execution_adapter import (
    ENTRY_ZONE_GAP_TOLERANCE,
    TERMINAL_STATUSES,
    bracket_leg_client_id,
    latest_live_states,
    load_decision_records,
    read_order_rows,
)

logger = logging.getLogger("pipeline.settle")

OUTCOMES_NAME = "outcomes.jsonl"
SETTLE_LOG_NAME = "settle.log"

#: Budget for the adapter-refresh subprocess — well inside the orchestrator's
#: 15-minute settle-step budget, leaving room for the outcomes computation.
REFRESH_TIMEOUT_S = 600.0

_HORIZONS = (("d1", 1), ("d5", 5), ("d20", 20))
#: The split-scaled entry mid more than this share off the last close before
#: the decision ⇒ the plan and the bars are on different price scales (a
#: split the history does not list yet) and neither replay is computed. The
#: plan validator held the mid within ±10 % of that close (the ledger's 239
#: BUY plans to 2026-11-28: at most 8.9 %), so 12 % leaves room for a vendor
#: revision and is sure to catch an unlisted ratio of 5:4 or more (4:5 or
#: less); a smaller one only when the mid sits near the close — no guard can
#: tell an unlisted 11:10 from a plan 9 % under the close.
SCALE_TOLERANCE = 0.12
#: The benchmark — the calendar — has printed this many sessions past the
#: order's without the ticker's bar for it ⇒ the verdict is drawn: the market
#: was closed that day (no benchmark bar either: a holiday run placed
#: nothing) or the ticker did not trade it (``session_unread``). Fewer, and
#: the replay waits — a vendor hole may still be repaired.
EXECUTION_GAP_SESSIONS = 5
#: An inferred verdict (``session_unread`` or ``session_closed``) keeps its
#: row open until this many weekdays have passed since it was written —
#: counted in the session's local dates, as the slots run on its weekdays, so
#: a Friday verdict is re-read Monday and Tuesday whatever the slot clock's
#: jitter: the one-time backfill draws it on its first read (every legacy row
#: is weeks old), and that read may be the one with the vendor hole.
UNREAD_RECHECK_WEEKDAYS = 3


def _weekdays_after(start: date, end: date) -> int:
    """Weekdays ``d`` with ``start < d <= end``."""
    return sum(1 for k in range(1, (end - start).days + 1) if (start + timedelta(days=k)).weekday() < 5)
_CLOSE_CID_RE = re.compile(r"-close-[1-9][0-9]*$")
_EPS = 1e-9

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split()) or exc.__class__.__name__


# ---------------------------------------------------------------------------
# Market hours (anchor rule inputs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarketHours:
    """Regular-session open/close a symbol's daily bar maps to."""

    tz: str
    open_time: tuple[int, int]
    close_time: tuple[int, int]


#: Suffix → market hours for every dotted suffix in :data:`BENCHMARK_MAP`;
#: everything else (plain US listings, unrecognised suffixes) uses New York —
#: the same fallback posture as the benchmark suffix map. Covering all mapped
#: suffixes matters for the no-lookahead anchor rule: with the New York
#: fallback a post-close decision on e.g. a Tokyo listing would map that day's
#: already-elapsed close to a future instant and anchor d0 BEFORE decided_at.
_MARKET_HOURS: dict[str, MarketHours] = {
    ".SS": MarketHours("Asia/Shanghai", (9, 30), (15, 0)),
    ".SZ": MarketHours("Asia/Shanghai", (9, 30), (15, 0)),
    ".HK": MarketHours("Asia/Hong_Kong", (9, 30), (16, 0)),
    ".T": MarketHours("Asia/Tokyo", (9, 0), (15, 30)),
    ".L": MarketHours("Europe/London", (8, 0), (16, 30)),
    ".NS": MarketHours("Asia/Kolkata", (9, 15), (15, 30)),
    ".BO": MarketHours("Asia/Kolkata", (9, 15), (15, 30)),
    ".TO": MarketHours("America/Toronto", (9, 30), (16, 0)),
    ".AX": MarketHours("Australia/Sydney", (10, 0), (16, 0)),
}
_DEFAULT_MARKET_HOURS = MarketHours("America/New_York", (9, 30), (16, 0))


def market_hours(symbol: str) -> MarketHours:
    upper = symbol.upper()
    for suffix, hours in _MARKET_HOURS.items():
        if upper.endswith(suffix):
            return hours
    return _DEFAULT_MARKET_HOURS


def close_instant(day: date, hours: MarketHours) -> datetime:
    hour, minute = hours.close_time
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(hours.tz))


def open_instant(day: date, hours: MarketHours) -> datetime:
    hour, minute = hours.open_time
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(hours.tz))


# ---------------------------------------------------------------------------
# Benchmark resolution (suffix map — mirror of tradingagents' benchmark_map)
# ---------------------------------------------------------------------------

#: Verbatim mirror of ``tradingagents.default_config.DEFAULT_CONFIG["benchmark_map"]``
#: (test-pinned parity). Each map entry's benchmark trades in the ticker's own
#: market, so the ticker's market hours drive the benchmark anchor too, while
#: the benchmark's *own* bar dates define its calendar.
BENCHMARK_MAP: dict[str, str] = {
    ".NS": "^NSEI",  # NSE India (Nifty 50)
    ".BO": "^BSESN",  # BSE India (Sensex)
    ".T": "^N225",  # Tokyo (Nikkei 225)
    ".HK": "^HSI",  # Hong Kong (Hang Seng)
    ".L": "^FTSE",  # London (FTSE 100)
    ".TO": "^GSPTSE",  # Toronto (TSX Composite)
    ".AX": "^AXJO",  # Australia (ASX 200)
    ".SS": "000001.SS",  # Shanghai (SSE Composite)
    ".SZ": "399001.SZ",  # Shenzhen (SZSE Component)
    "": "SPY",  # default for US-listed tickers (no suffix)
}


def resolve_benchmark(ticker: str) -> str:
    """Suffix-based benchmark resolution (``tradingagents``' rule): first
    matching suffix wins; no dotted suffix (or an unrecognised one, e.g.
    ``BRK.B``) falls back to the empty-suffix entry."""
    upper = ticker.upper()
    for suffix, benchmark in BENCHMARK_MAP.items():
        if suffix and upper.endswith(suffix):
            return benchmark
    return BENCHMARK_MAP[""]


# ---------------------------------------------------------------------------
# Daily bars (injectable fetcher; default yfinance)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DailyBar:
    """One session: ``open``..``close`` split-adjusted only (the plan's own
    kind of price, so the replays compare like with like); ``adj_close`` also
    dividend-adjusted, for the returns (``None`` ⇒ ``close``)."""

    date: date
    open: float
    high: float
    low: float
    close: float
    adj_close: float | None = None
    #: The read's adjusted closes were incomplete: no returns from this
    #: series this run (a stored return is kept, never re-based).
    no_returns: bool = False

    @property
    def return_close(self) -> float:
        return self.close if self.adj_close is None else self.adj_close


#: ``(symbol, start, end) -> daily bars`` (dates inclusive; order irrelevant —
#: the settle step sorts and applies the no-lookahead close filter itself).
BarsFetcher = Callable[[str, date, date], "list[DailyBar]"]


def _history(symbol: str, start: date, end: date):
    """One yfinance daily history read: split-only OHLC, the adjusted close
    and the actions columns (the bars and the splits both come from it)."""
    import yfinance as yf

    from tradingagents.dataflows.symbol_utils import normalize_symbol

    return yf.Ticker(normalize_symbol(symbol)).history(
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),
        interval="1d",
        auto_adjust=False,
        actions=True,
    )


def _bars_from(history, symbol: str) -> list[DailyBar]:
    if history is None or history.empty:
        return []
    bars: list[DailyBar] = []
    for idx, row in history.iterrows():
        values = [row.get(field) for field in ("Open", "High", "Low", "Close")]
        if any(value is None or not math.isfinite(float(value)) for value in values):
            continue
        adjusted = row.get("Adj Close")
        usable = adjusted is not None and math.isfinite(float(adjusted)) and float(adjusted) > 0
        bars.append(DailyBar(idx.date(), *(float(value) for value in values),
                             adj_close=float(adjusted) if usable else None))
    if any(bar.adj_close is None for bar in bars):
        # One basis per series, and never a silent re-basing: a read with an
        # incomplete adjusted close computes no returns (the stored ones stand).
        logger.warning("daily bars for %s lack an Adj Close on some row — no returns from this read", symbol)
        bars = [DailyBar(bar.date, bar.open, bar.high, bar.low, bar.close, no_returns=True) for bar in bars]
    return bars


def _splits_from(history) -> list[tuple[date, float]] | None:
    if history is None or history.empty or "Stock Splits" not in history.columns:
        return None
    splits: list[tuple[date, float]] = []
    for idx, ratio in history["Stock Splits"].items():
        value = float(ratio)
        if math.isfinite(value) and value > 0 and value != 1.0:
            splits.append((idx.date(), value))
    return splits


def default_bars_fetcher(symbol: str, start: date, end: date) -> list[DailyBar]:
    """Daily OHLC from the same yfinance series the rest of the pipeline uses
    (symbol normalized identically). The OHLC are split-adjusted only and
    ``adj_close`` is yfinance's dividend-adjusted close — the value its
    default ``auto_adjust`` serves as Close, so the returns are unchanged
    while a later dividend no longer moves the highs and lows the replays
    compare with plan levels (2026-11-28: MSFT's 11-19 dividend turned a
    10-16 target-first replay into a stop on a re-settle). Any failure
    returns no bars — the caller then simply computes nothing new this run."""
    try:
        return _bars_from(_history(symbol, start, end), symbol)
    except Exception as exc:
        logger.warning("daily bars fetch failed for %s: %s", symbol, _one_line(exc))
        return []


#: ``(symbol, start, end) -> [(effective date, ratio)]`` (a 2-for-1 split is
#: 2.0), ``[]`` when the history lists none, ``None`` when it could not be
#: read — the replays then wait for a later run.
SplitsFetcher = Callable[[str, date, date], "list[tuple[date, float]] | None"]


def default_splits_fetcher(symbol: str, start: date, end: date) -> list[tuple[date, float]] | None:
    """Splits from the same yfinance daily history the bars come from (its
    ``Stock Splits`` column, read on every row — the split day's own prices
    may be missing, as SNDK's were after 2026-11-20). An empty or failed read
    is ``None``: unknown, not "no splits"."""
    try:
        return _splits_from(_history(symbol, start, end))
    except Exception as exc:
        logger.warning("split history fetch failed for %s: %s", symbol, _one_line(exc))
        return None


def default_bars_and_splits(symbol: str, start: date, end: date
                            ) -> tuple[list[DailyBar], list[tuple[date, float]] | None]:
    """Both from one history read — what settle uses with no fetcher
    injected (one network call per symbol, and bars and splits can never
    straddle a vendor adjustment)."""
    try:
        history = _history(symbol, start, end)
    except Exception as exc:
        logger.warning("daily bars fetch failed for %s: %s", symbol, _one_line(exc))
        return [], None
    try:  # a malformed frame costs that symbol this run, never the run
        bars = _bars_from(history, symbol)
    except Exception as exc:
        logger.warning("daily bars unreadable for %s: %s", symbol, _one_line(exc))
        bars = []
    try:
        splits = _splits_from(history)
    except Exception as exc:
        logger.warning("split history unreadable for %s: %s", symbol, _one_line(exc))
        splits = None
    return bars, splits


def _no_splits(_symbol: str, _start: date, _end: date) -> list[tuple[date, float]]:
    return []


def split_factor(splits: Sequence[tuple[date, float]], decided_at: datetime, hours: MarketHours) -> float:
    """The ratio the bars' prices are divided by relative to the decision
    day's: every split taking effect at a session open after ``decided_at``
    (a split effective the day of a pre-open decision counts — the plan was
    priced before it)."""
    factor = 1.0
    for day, ratio in splits:
        if open_instant(day, hours) > decided_at:
            factor *= ratio
    return factor


def usable_bars(bars: Sequence[DailyBar], hours: MarketHours, now: datetime) -> list[DailyBar]:
    """Date-sorted bars whose regular-session close has already happened —
    an in-progress (or lookahead) bar is never treated as a close."""
    ordered = sorted(bars, key=lambda bar: bar.date)
    return [bar for bar in ordered if close_instant(bar.date, hours) <= now]


def anchor_index(
    bars: Sequence[DailyBar], decided_at: datetime, hours: MarketHours
) -> int | None:
    """Index of ``d0``: the first bar whose close is at/after ``decided_at``
    (contract anchor rule — a run finishing after the open still anchors to
    that same day's close, which is in its future). ``None`` until that close
    exists in the usable series."""
    for index, bar in enumerate(bars):
        if close_instant(bar.date, hours) >= decided_at:
            return index
    return None


def horizon_returns(bars: Sequence[DailyBar], i0: int | None) -> HorizonReturns:
    """close(d0 + h) / close(d0) − 1 per horizon; null until computable, and
    null for a series whose adjusted closes the read left incomplete."""
    if i0 is None or any(bar.no_returns for bar in bars):
        return HorizonReturns()
    base = bars[i0].return_close
    values: dict[str, float | None] = {}
    for label, horizon in _HORIZONS:
        j = i0 + horizon
        values[label] = bars[j].return_close / base - 1.0 if base > 0 and j < len(bars) else None
    return HorizonReturns(**values)


# ---------------------------------------------------------------------------
# Plan replay (BUY + plan_valid only)
# ---------------------------------------------------------------------------


def replay_plan(
    plan: TradePlan,
    bars: Sequence[DailyBar],
    decided_at: datetime,
    hours: MarketHours,
    factor: float = 1.0,
) -> PlanReplay | None:
    """Contract plan replay on bars strictly after ``decided_at``.

    ``None`` while no eligible bar exists yet (nothing to replay). A bar is
    eligible only when its session open is at/after ``decided_at`` — the bar
    containing the decision instant would replay prices from before the
    decision. The entry window is ``horizon_days`` trading days from the
    return anchor; ``entry_hit: false`` is asserted only once that whole
    window has printed — while bars inside it are still pending the outcome
    is undetermined and stays null, exactly like an uncomputable horizon
    return. The exit scan (bars after the entry bar) is unbounded, so a
    pending exit resolves on a later settle run. ``factor`` puts the plan's
    levels on the bars' split-adjusted scale (:func:`split_factor`).
    """
    levels = _levels(plan, factor)
    if levels is None:
        return None
    _low, entry, stop, target = levels
    i0 = anchor_index(bars, decided_at, hours)
    eligible = [
        (index, bar)
        for index, bar in enumerate(bars)
        if open_instant(bar.date, hours) >= decided_at
    ]
    if i0 is None or not eligible:
        return None
    entry_index = next(
        (index for index, bar in eligible if index <= i0 + plan.horizon_days and bar.low <= entry),
        None,
    )
    if entry_index is None:
        if len(bars) <= i0 + plan.horizon_days:
            # The entry window has not fully elapsed and no bar has touched
            # the zone — entry_hit is still undetermined, not false.
            return None
        return PlanReplay(
            entry_hit=False, stop_hit_first=False, target_hit_first=False, ambiguous=False
        )
    for bar in bars[entry_index + 1 :]:
        stop_touch = bar.low <= stop
        target_touch = bar.high >= target
        if stop_touch and target_touch:
            # Both levels inside one daily bar: intraday order unknowable.
            return PlanReplay(
                entry_hit=True, stop_hit_first=False, target_hit_first=False, ambiguous=True
            )
        if stop_touch:
            return PlanReplay(
                entry_hit=True,
                stop_hit_first=True,
                target_hit_first=False,
                ambiguous=False,
                realized_rr=(stop - entry) / (entry - stop),
            )
        if target_touch:
            return PlanReplay(
                entry_hit=True,
                stop_hit_first=False,
                target_hit_first=True,
                ambiguous=False,
                realized_rr=(target - entry) / (entry - stop),
            )
    # Entered, no exit level touched yet — rr stays null until one is.
    return PlanReplay(
        entry_hit=True, stop_hit_first=False, target_hit_first=False, ambiguous=False
    )


def _levels(plan: TradePlan, factor: float) -> tuple[float, float, float, float] | None:
    """``(entry_zone[0], entry_zone[1], stop, targets[0])`` on the bars'
    scale, or ``None`` for a plan no replay can run (plan_valid should
    preclude it; stay defensive)."""
    if (
        plan.entry_zone is None
        or len(plan.entry_zone) != 2
        or plan.stop is None
        or not plan.targets
        or plan.horizon_days is None
        or not (factor > 0 and math.isfinite(factor))
    ):
        return None
    low, entry, stop, target = (value / factor for value in (*plan.entry_zone, plan.stop, plan.targets[0]))
    if entry - stop <= 0:
        return None
    return low, entry, stop, target


def replay_execution(
    plan: TradePlan,
    bars: Sequence[DailyBar],
    decided_at: datetime,
    hours: MarketHours,
    factor: float = 1.0,
    session_day: date | None = None,
) -> ExecutionReplay | None:
    """The adapter's order on ``session_day`` (:func:`order_session`; ledger
    contract "execution replay"); ``None`` without it or the ticker's bar for
    it — the one-session order is never replayed on another day. The daily
    bar stands in for the 09:45 quote the adapter checks: S8a on its open, the fill at the open when the open is
    inside the limit, else at the limit when the low reaches it. On the fill
    bar a target touch after a limit fill is ``ambiguous`` (its high may
    precede the fill); a stop touch is a stop (prices crossed the limit on
    their way down). Later bars exit at the open when it gaps through a
    level."""
    levels = _levels(plan, factor)
    if levels is None:
        return None
    low, entry, stop, target = levels
    if session_day is None or open_instant(session_day, hours) < decided_at:
        return None
    first = next((i for i, bar in enumerate(bars) if bar.date == session_day), None)
    if first is None:
        return None
    day = bars[first]
    if day.open < low * (1 - ENTRY_ZONE_GAP_TOLERANCE):
        return ExecutionReplay(session_date=session_day, entry_filled=False, below_entry_zone=True,
                               stop_hit_first=False, target_hit_first=False, ambiguous=False)
    if day.open <= entry:
        fill, at_open = day.open, True
    elif day.low <= entry:
        fill, at_open = entry, False
    else:
        return ExecutionReplay(session_date=session_day, entry_filled=False, below_entry_zone=False,
                               stop_hit_first=False, target_hit_first=False, ambiguous=False)
    risk = entry - stop

    def outcome(kind: str | None, exit_price: float | None = None) -> ExecutionReplay:
        return ExecutionReplay(
            session_date=session_day,
            entry_filled=True,
            below_entry_zone=False,
            fill_price=fill * factor,
            stop_hit_first=kind == "stop",
            target_hit_first=kind == "target",
            ambiguous=kind == "ambiguous",
            realized_rr=(exit_price - fill) / risk if exit_price is not None else None,
        )

    if fill <= stop:  # opened through the stop: its leg triggers at the fill
        return outcome("stop", fill)
    stop_touch, target_touch = day.low <= stop, day.high >= target
    if target_touch and (stop_touch or not at_open):
        return outcome("ambiguous")
    if stop_touch:
        return outcome("stop", stop)
    if target_touch:
        return outcome("target", target)
    for bar in bars[first + 1 :]:
        if bar.open <= stop:
            return outcome("stop", bar.open)
        if bar.open >= target:
            return outcome("target", bar.open)
        if bar.low <= stop and bar.high >= target:
            return outcome("ambiguous")
        if bar.low <= stop:
            return outcome("stop", stop)
        if bar.high >= target:
            return outcome("target", target)
    return outcome(None)  # filled, no exit yet — R stays null until one


def _has(series: Sequence[DailyBar], day: date) -> bool:
    return any(bar.date == day for bar in series)


def order_session(record: DecisionRecord, bars: Sequence[DailyBar], bench_bars: Sequence[DailyBar],
                  hours: MarketHours) -> date | None:
    """The session the adapter's order lives in. A run decided before its
    date's open, or dated on a day neither series shows (a closed day — the
    market-day guard places nothing), has its own date: the 09:45 submit
    runs then. A run decided after that open is replayed on the first
    session opening at/after ``decided_at`` that either series shows (a
    counterfactual: a same-day submission cannot be replayed from a daily
    bar). ``None`` while the benchmark — the calendar — shows no session
    after the decision yet (a failed or stale read never lets a gap in the
    ticker's series move the order)."""
    if record.decided_at < open_instant(record.date, hours) or not (
            _has(bars, record.date) or _has(bench_bars, record.date)):
        return record.date
    firsts = [next((bar.date for bar in series if open_instant(bar.date, hours) >= record.decided_at), None)
              for series in (bench_bars, bars)]
    if firsts[0] is None:
        return None
    return min(day for day in firsts if day is not None)


def execution_outcome(
    record: DecisionRecord,
    bars: Sequence[DailyBar],
    bench_bars: Sequence[DailyBar],
    hours: MarketHours,
    factor: float,
    stored: Mapping | None,
) -> ExecutionReplay | None:
    """The execution replay for ``record``, or ``None`` — not yet computed,
    the stored value (if any) standing. The ticker's bar for the order's
    session proves it traded. Without it a stored replay is never rewritten
    (a gap in this read is not news) — save a ``session_closed`` one, whose
    session is re-derived on each recheck — and the verdict waits until the
    benchmark — the calendar — has printed :data:`EXECUTION_GAP_SESSIONS`
    sessions past the order's (a vendor hole may still be repaired): no
    benchmark bar for it either means a closed day, the order placed
    nothing; else the ticker did not trade it (a suspension, a delisting or
    a hole) — ``session_unread``, unknown, and final once its recheck has
    passed (:data:`UNREAD_RECHECK_WEEKDAYS`). Each is logged with the run."""
    # A stored replay names its session: a recompute keeps it, so a later
    # read missing that day can never move the order. A stored closed day
    # is the one exception: it was inferred from both series missing the
    # date, so a recheck derives the session afresh — a healed read may show
    # the date open (a post-open run then replays on the next session) or
    # only the benchmark back (``session_unread``).
    if not bars:
        return None  # an empty read (a failed or unparsable fetch) is no evidence of anything
    pinned = stored is not None and not stored.get("session_closed")
    session_day = (date.fromisoformat(str(stored["session_date"])) if pinned
                   else order_session(record, bars, bench_bars, hours))
    if session_day is None:
        return None
    if _has(bars, session_day):
        return replay_execution(record.plan, bars, record.decided_at, hours, factor, session_day)
    if pinned:
        return None
    day = session_day.isoformat()
    # Every wait is bounded by the benchmark — the calendar: once it has
    # printed EXECUTION_GAP_SESSIONS sessions past the order's, the verdict
    # is drawn and the row can become final.
    settled_calendar = sum(1 for bar in bench_bars if bar.date > session_day) >= EXECUTION_GAP_SESSIONS
    if _has(bench_bars, session_day):
        if not settled_calendar:
            logger.warning("%s: no %s bar on %s yet — the execution replay waits", record.run_id,
                           record.ticker, day)
            return None  # the bar may be on its way, or a vendor hole may be repaired
        logger.warning("%s: no %s bar on %s (a suspension, a delisting or a vendor hole) — execution "
                       "replay unknown", record.run_id, record.ticker, day)
        return ExecutionReplay(session_date=session_day, entry_filled=False, below_entry_zone=False,
                               session_unread=True, stop_hit_first=False, target_hit_first=False,
                               ambiguous=False)
    if settled_calendar:
        logger.warning("%s: no market session on %s after %d sessions — the order placed nothing",
                       record.run_id, day, EXECUTION_GAP_SESSIONS)
        return ExecutionReplay(session_date=session_day, entry_filled=False, below_entry_zone=False,
                               session_closed=True, stop_hit_first=False, target_hit_first=False,
                               ambiguous=False)
    logger.warning("%s: no market session on %s yet — the execution replay waits", record.run_id, day)
    return None


def _scale_ok(mid: float, bars: Sequence[DailyBar], decided_at: datetime, hours: MarketHours) -> bool:
    """The split-scaled entry mid and the last close before ``decided_at`` —
    the close the plan validator checked the mid against — are on one price
    scale (within :data:`SCALE_TOLERANCE`). Without such a bar the first bar
    stands in; without any bar there is nothing to replay yet."""
    before = [bar for bar in bars if close_instant(bar.date, hours) < decided_at]
    reference = before[-1] if before else next(iter(bars), None)
    if reference is None or not reference.close > 0:
        return True
    return abs(mid / reference.close - 1.0) <= SCALE_TOLERANCE


def _wants_replay(record: DecisionRecord) -> bool:
    return (
        record.decision == "BUY"
        and record.plan_valid
        and record.plan is not None
        and record.plan.action == "BUY"
    )


# ---------------------------------------------------------------------------
# Paper block (orders.jsonl join)
# ---------------------------------------------------------------------------


def _row_instant(row: Mapping) -> datetime:
    raw = row.get("written_at")
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
    return datetime.min.replace(tzinfo=timezone.utc)


def _run_executed_live(record: DecisionRecord, order_rows: list[dict]) -> bool:
    """A live ``submitted`` row for the run's ``run_id`` — dry-run rows never
    count (ledger contract: paper is null when the run never executed)."""
    return any(
        row.get("kind") == "submitted"
        and row.get("dry_run") is False
        and row.get("run_id") == record.run_id
        for row in order_rows
    )


def _own_entry_cid(record: DecisionRecord) -> str:
    return f"{record.date.isoformat()}-{record.session}-{record.ticker}-entry"


def _own_leg_exits(record: DecisionRecord, states: Mapping[str, dict]) -> list[tuple[datetime, float, float]]:
    """``(instant, price, qty)`` of each fill the run's own bracket legs
    recorded — whenever written: the ids tie them to its entry."""
    exits: list[tuple[datetime, float, float]] = []
    for leg_name in BRACKET_LEGS:
        info = states.get(bracket_leg_client_id(_own_entry_cid(record), leg_name))
        leg = info["latest"] if info is not None else None
        if leg is not None and leg.get("ticker") == record.ticker:
            price, qty = leg.get("filled_avg_price"), leg.get("filled_qty")
            if price is not None and qty:  # a canceled leg may still carry a partial fill
                exits.append((_row_instant(leg), float(price), float(qty)))
    return exits


def _legs_outsell(leg_exits: list[tuple[datetime, float, float]], entry_qty: float) -> bool:
    """The entry's own legs never sell more than it bought — unless the units
    changed (a split while held). Legs only add fills, so it stays true."""
    return sum(qty for _moment, _price, qty in leg_exits) > entry_qty + _EPS


def compute_paper(record: DecisionRecord, order_rows: list[dict]) -> PaperOutcome | None:
    """Realized paper P&L for the run's position, or ``None``.

    ``None`` when the run never executed live (no live ``submitted`` row for
    its ``run_id`` — dry-run rows never count) or when no realized P&L is
    computable yet (entry not filled, or nothing closed). Current order state
    is the greatest ``written_at`` per ``client_order_id`` over live rows
    (ledger current-state rule). The entry is the RECORD's own: its client id
    is deterministic — ``<date>-<session>-<ticker>-entry``, entries are never
    re-submitted and a re-entry is a new date — so a later round trip on the
    same ticker can never rewrite this run's realized P&L (nor is one
    position's P&L ever attributed to a second run_id). Its bracket legs'
    fills (``<entry id>-stop`` / ``-target`` refresh rows — the broker mints
    the legs) exit it whenever recorded: the ids tie them to this entry.
    Closes are still matched at the ticker level (the close of a BUY run's
    position may have been submitted under a later SELL run's id, or a
    refresh re-submission), but only fills inside this entry's position
    window: at/after its fill and before the ticker's next filled entry.
    """
    if not _run_executed_live(record, order_rows):
        return None
    states = latest_live_states(order_rows)
    own_entry_cid = _own_entry_cid(record)
    entry_time: datetime | None = None
    entry_price: float | None = None
    entry_qty: float | None = None
    other_entry_times: list[datetime] = []
    closes: list[tuple[datetime, float, float]] = []
    leg_exits = _own_leg_exits(record, states)
    for cid, info in states.items():
        sub = info["submitted"]  # leg ids carry refresh rows only: never matched here
        if sub is None or sub.get("ticker") != record.ticker:
            continue
        latest = info["latest"] or sub
        price = latest.get("filled_avg_price")
        qty = latest.get("filled_qty")
        if price is None or not qty:
            continue
        moment = _row_instant(latest)
        if cid.endswith("-entry"):  # any fill opened a position, whatever the order's final status
            if cid == own_entry_cid:
                entry_time, entry_price, entry_qty = moment, float(price), float(qty)
            else:
                other_entry_times.append(moment)
        elif _CLOSE_CID_RE.search(cid):
            # Any close with fill evidence realizes P&L — an expired DAY limit
            # can still carry a partial fill.
            closes.append((moment, float(price), float(qty)))
    if entry_time is None or entry_price is None or not entry_qty:
        return None
    if _legs_outsell(leg_exits, entry_qty):
        # No P&L from mixed units; the row is final (:func:`_paper_impossible`).
        logger.warning("%s: bracket legs exited more shares than the entry filled — no paper P&L",
                       record.run_id)
        return None
    # Closes at/after the NEXT round trip's entry belong to that position.
    window_end = min((t for t in other_entry_times if t > entry_time), default=None)
    fills = sorted(
        [
            *leg_exits,
            *(c for c in closes if c[0] >= entry_time and (window_end is None or c[0] < window_end)),
        ],
        key=lambda c: c[0],
    )
    remaining = entry_qty
    realized = 0.0
    closed_qty = 0.0
    for _moment, price, qty in fills:
        take = min(qty, remaining)
        if take <= 0:
            break
        realized += (price - entry_price) * take
        closed_qty += take
        remaining -= take
    if closed_qty <= 0:
        return None
    return PaperOutcome(realized_pnl=realized, closed=remaining <= _EPS)


# ---------------------------------------------------------------------------
# outcomes.jsonl state (current record = greatest settled_at per run_id)
# ---------------------------------------------------------------------------


def read_latest_outcomes(ledger_dir: str | Path) -> dict[str, OutcomeRecord]:
    path = Path(ledger_dir) / OUTCOMES_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    latest: dict[str, OutcomeRecord] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = OutcomeRecord.parse_lenient(json.loads(line))
        except Exception as exc:
            logger.warning("outcomes.jsonl: skipping unparseable row (%s)", _one_line(exc))
            continue
        current = latest.get(record.run_id)
        if current is None or record.settled_at >= current.settled_at:
            latest[record.run_id] = record
    return latest


_PAYLOAD_KEYS = ("returns", "benchmark_returns", "plan_replay", "execution_replay", "paper")


def _outcome_payload(record: OutcomeRecord) -> dict:
    dumped = record.model_dump(mode="json")
    return {key: dumped[key] for key in _PAYLOAD_KEYS}


def _replay_rank(replay: Mapping | None) -> int:
    """How far a replay has progressed: 0 = no entry, 1 = entered (exit
    pending), 2 = exit resolved. With a monotonically growing bar history a
    legitimate re-replay can only advance."""
    if replay is None:
        return -1
    if replay["stop_hit_first"] or replay["target_hit_first"] or replay["ambiguous"]:
        return 2
    return 1 if replay["entry_hit"] else 0


def _execution_rank(replay: Mapping | None) -> int:
    """:func:`_replay_rank` for the execution replay: an unfilled one-session
    order — or an unread session — (0) is as final as a resolved exit (2)."""
    if replay is None:
        return -1
    if replay["stop_hit_first"] or replay["target_hit_first"] or replay["ambiguous"]:
        return 2
    return 1 if replay["entry_filled"] else 0


def _merge_payloads(computed: dict, existing: dict | None) -> dict:
    """Computed values win where present; a null never overwrites a stored
    value, and a replay never moves backwards — a transient/partial bars
    fetch must not regress a settled horizon or demote a resolved replay."""
    if existing is None:
        return computed
    merged: dict = {}
    for key in ("returns", "benchmark_returns"):
        merged[key] = {
            label: computed[key][label] if computed[key][label] is not None else existing[key][label]
            for label, _ in _HORIZONS
        }
    replay = computed["plan_replay"]
    if _replay_rank(replay) < _replay_rank(existing["plan_replay"]):
        replay = existing["plan_replay"]
    merged["plan_replay"] = replay
    execution = computed["execution_replay"]
    if _execution_rank(execution) < _execution_rank(existing["execution_replay"]):
        execution = existing["execution_replay"]
    merged["execution_replay"] = execution
    merged["paper"] = computed["paper"] if computed["paper"] is not None else existing["paper"]
    return merged


def _has_content(payload: dict) -> bool:
    return (
        any(value is not None for value in payload["returns"].values())
        or any(value is not None for value in payload["benchmark_returns"].values())
        or payload["plan_replay"] is not None
        or payload["execution_replay"] is not None
        or payload["paper"] is not None
    )


def _fully_settled(record: DecisionRecord, payload: dict, order_rows: list[dict], *,
                   settled_at: datetime | None = None, now: datetime | None = None) -> bool:
    """True when the stored record can never change again: every horizon
    present on both return series, both replays terminal (exit resolved or
    ambiguous — rank 2 — or the entry window elapsed without entry, the
    order unfilled or its session unread or closed — rank 0 — or no replay
    wanted; an inferred one, ``session_unread`` or ``session_closed``, only
    once :data:`UNREAD_RECHECK_WEEKDAYS` have passed since ``settled_at``,
    which a caller passing no ``settled_at`` / ``now`` skips), and the paper
    block final (closed, or impossible — :func:`_paper_impossible`; an open
    position keeps settling).
    Such records skip the bars fetch entirely — without this cutoff every
    historical decision row would refetch its ticker AND benchmark daily
    series on every slot, growing settle's yfinance call volume without bound
    against the orchestrator's fixed settle-step budget."""
    for key in ("returns", "benchmark_returns"):
        if any(payload[key][label] is None for label, _ in _HORIZONS):
            return False
    if _wants_replay(record) and (
        _replay_rank(payload["plan_replay"]) not in (0, 2)
        or _execution_rank(payload["execution_replay"]) not in (0, 2)
    ):
        # A null execution replay is one not computed yet — a row settled
        # before the field existed backfills it, and a failed split read is
        # retried; an unknowable one is stored as ``session_unread`` or
        # ``session_closed``.
        return False
    execution = payload["execution_replay"]
    inferred = execution is not None and (execution.get("session_unread") or execution.get("session_closed"))
    if inferred and settled_at is not None and now is not None:
        # Dates in the session's zone, where the slots' weekday gate counts
        # (a .AX name settles in the us session): no slot time crosses a day.
        zone = ZoneInfo(SESSION_TZ[record.session])
        if _weekdays_after(settled_at.astimezone(zone).date(), now.astimezone(zone).date()) < UNREAD_RECHECK_WEEKDAYS:
            return False  # re-read for a few weekdays: the read that drew it may have had the hole
    paper = payload["paper"]
    if paper is not None and paper["closed"]:
        return True
    # An open block is final too once no paper can be computed again.
    return _paper_impossible(record, order_rows)


def _paper_impossible(record: DecisionRecord, order_rows: list[dict]) -> bool:
    """No paper P&L can be computed for the run again: it never executed
    live, it holds no entry of its own (a SELL's close realizes the BUY run's
    position), its own entry ended without a fill, or its own legs exited
    more shares than it filled (:func:`compute_paper` never mixes units, and
    legs only add fills — a block stored open before stays as it was)."""
    if not _run_executed_live(record, order_rows):
        return True
    states = latest_live_states(order_rows)
    own = states.get(_own_entry_cid(record))
    if own is None or own["submitted"] is None:
        return True
    latest = own["latest"] or own["submitted"]
    status = str(latest.get("broker_status") or "").lower()
    filled = latest.get("filled_qty")
    if filled and _legs_outsell(_own_leg_exits(record, states), float(filled)):
        return True
    # Ended unfilled; a ``filled`` status without a recorded quantity is a fill.
    return status in TERMINAL_STATUSES - {"filled"} and not filled


def _describe(payload: dict) -> str:
    def horizons(block: Mapping) -> str:
        present = ",".join(label for label, _ in _HORIZONS if block[label] is not None)
        return present or "-"

    replay = payload["plan_replay"]
    if replay is None:
        replay_text = "-"
    elif replay["ambiguous"]:
        replay_text = "ambiguous"
    elif replay["stop_hit_first"]:
        replay_text = "stop-first"
    elif replay["target_hit_first"]:
        replay_text = "target-first"
    elif replay["entry_hit"]:
        replay_text = "entry-hit"
    else:
        replay_text = "no-entry"
    execution = payload["execution_replay"]
    if execution is None:
        execution_text = "-"
    elif execution["below_entry_zone"]:
        execution_text = "below-entry-zone"
    elif execution.get("session_unread"):
        execution_text = "session-unread"
    elif execution.get("session_closed"):
        execution_text = "session-closed"
    elif not execution["entry_filled"]:
        execution_text = "no-fill"
    elif execution["ambiguous"]:
        execution_text = "ambiguous"
    elif execution["stop_hit_first"]:
        execution_text = "stop-first"
    elif execution["target_hit_first"]:
        execution_text = "target-first"
    else:
        execution_text = "filled"
    paper = payload["paper"]
    if paper is None:
        paper_text = "-"
    else:
        paper_text = f"pnl={paper['realized_pnl']:.2f}" + ("/closed" if paper["closed"] else "")
    return (
        f"returns={horizons(payload['returns'])} | "
        f"benchmark={horizons(payload['benchmark_returns'])} | "
        f"replay={replay_text} | execution={execution_text} | paper={paper_text}"
    )


# ---------------------------------------------------------------------------
# Adapter refresh (subprocess — settle never constructs a broker client)
# ---------------------------------------------------------------------------

#: ``(argv, timeout_s) -> (returncode, stdout, stderr)``.
RefreshRunner = Callable[[Sequence[str], float], "tuple[int, str, str]"]


def refresh_argv(config: PipelineConfig) -> list[str]:
    argv = [str(config.python_executable), "-m", "pipeline.execution_adapter", "refresh"]
    if config.sessions["us"].execution_time is not None:
        # Pre-market no quote passes S8; the deferred execute job re-submits
        # closes after the open (specs/orchestrator.md "Deferred us execution").
        argv.append("--no-close-resubmit")
    return argv


def default_refresh_runner(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
    proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def _last_nonempty_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def run_adapter_refresh(
    config: PipelineConfig, runner: RefreshRunner, timeout: float
) -> tuple[bool, str | None]:
    """Invoke ``execution_adapter refresh``; failures degrade to a warning
    (``(False, reason)``) — the outcomes computation proceeds regardless.
    An exit 0 is a success only when its final-line JSON summary reports
    ``errors: 0`` (orchestrator spec "Settle step (0)"): a leg read that
    failed or an entry the broker cannot return is counted there, not in the
    exit code."""
    argv = refresh_argv(config)
    try:
        returncode, stdout, stderr = runner(argv, timeout)
    except Exception as exc:  # adapter absent, spawn failure, timeout
        reason = f"adapter refresh could not run: {_one_line(exc)}"[:300]
        logger.warning("%s — outcome computation proceeds without it", reason)
        return False, reason
    if returncode != 0:
        detail = _last_nonempty_line(stderr) or f"exit {returncode}"
        reason = f"adapter refresh exited {returncode}: {detail}"[:300]
        logger.warning("%s — outcome computation proceeds without it", reason)
        return False, reason
    try:
        summary = json.loads(_last_nonempty_line(stdout or "") or "null")
    except json.JSONDecodeError:
        summary = None
    errors = summary.get("errors") if isinstance(summary, dict) else None
    if not isinstance(errors, int) or isinstance(errors, bool):
        reason = "adapter refresh exited 0 without a summary error count"
    elif errors > 0:
        reason = f"adapter refresh reported {errors} error{'s' if errors != 1 else ''}"
    else:
        return True, None
    logger.warning("%s — outcome computation proceeds", reason)
    return False, reason


# ---------------------------------------------------------------------------
# The settle run
# ---------------------------------------------------------------------------


def run_settle(
    *,
    config: PipelineConfig,
    session: str,
    slot_date: date | None = None,
    bars_fetcher: BarsFetcher | None = None,
    refresh_runner: RefreshRunner | None = None,
    clock: Clock = _utc_now,
    refresh_timeout: float = REFRESH_TIMEOUT_S,
    splits_fetcher: SplitsFetcher | None = None,
) -> dict:
    """Step 0: adapter refresh, then emit/refresh outcome records.

    Only this session's decision rows are settled (cn/us data stays disjoint —
    concurrent slots can never double-append the same run). Returns the stdout
    summary dict the orchestrator's outcome mapper parses. Each symbol's bars
    and splits are read once, from the earliest start a record to settle
    needs. Without ``splits_fetcher`` the splits come from yfinance only when
    the bars do (an injected ``bars_fetcher`` alone means no splits).
    """
    if session not in SESSIONS:
        raise ValueError(f"unknown session {session!r} — expected one of {sorted(SESSIONS)}")
    now = clock()
    slot_date = slot_date or session_date(session, now)
    combined = bars_fetcher is None and splits_fetcher is None  # the defaults: one read per symbol
    fetch = bars_fetcher or default_bars_fetcher
    fetch_splits = splits_fetcher or (default_splits_fetcher if bars_fetcher is None else _no_splits)

    refresh_ok, refresh_error = run_adapter_refresh(
        config, refresh_runner or default_refresh_runner, refresh_timeout
    )

    records = [r for r in load_decision_records(config.ledger_dir) if r.session == session]
    order_rows = read_order_rows(config.ledger_dir)
    existing = read_latest_outcomes(config.ledger_dir)
    outcomes_path = Path(config.ledger_dir) / OUTCOMES_NAME
    log_path = Path(config.ledger_dir) / SETTLE_LOG_NAME
    end = now.date() + timedelta(days=1)

    settled = 0
    skipped = 0
    due: list[tuple[DecisionRecord, dict | None]] = []
    # A few calendar days of slack before the decision date keeps the anchor
    # scan robust; d20 needs bars well past it, up to today. One read per
    # symbol from the earliest start any record to settle needs: a longer
    # series anchors and replays identically (both scan by instant, not
    # position), and a one-time backfill stays a read per symbol.
    starts: dict[str, date] = {}
    for record in records:
        if record.decision == "ERROR":
            skipped += 1
            continue
        prior = existing.get(record.run_id)
        prior_payload = _outcome_payload(prior) if prior is not None else None
        if prior_payload is not None and _fully_settled(record, prior_payload, order_rows,
                                                        settled_at=prior.settled_at, now=now):
            skipped += 1  # terminal record — nothing can change; skip the fetches
            continue
        due.append((record, prior_payload))
        start = record.date - timedelta(days=7)
        for symbol in (record.ticker, resolve_benchmark(record.ticker)):
            starts[symbol] = min(start, starts.get(symbol, start))
    fetch_cache: dict[str, list[DailyBar]] = {}
    splits_cache: dict[str, list[tuple[date, float]] | None] = {}

    def read(symbol: str) -> None:
        if combined:
            fetch_cache[symbol], splits_cache[symbol] = default_bars_and_splits(symbol, starts[symbol], end)
        else:
            fetch_cache[symbol] = fetch(symbol, starts[symbol], end)

    def bars_for(symbol: str, hours: MarketHours) -> list[DailyBar]:
        if symbol not in fetch_cache:
            read(symbol)
        return usable_bars(fetch_cache[symbol], hours, now)

    def splits_for(symbol: str) -> list[tuple[date, float]] | None:
        if symbol not in splits_cache:
            if combined and symbol not in fetch_cache:
                read(symbol)
            else:
                splits_cache[symbol] = fetch_splits(symbol, starts[symbol], end)
        return splits_cache[symbol]

    for record, prior_payload in due:
        hours = market_hours(record.ticker)
        bars = bars_for(record.ticker, hours)
        i0 = anchor_index(bars, record.decided_at, hours)
        returns = horizon_returns(bars, i0)
        # The benchmark's own bar dates are its calendar; its session hours are
        # the ticker's market's (every BENCHMARK_MAP entry is that market's
        # own index).
        bench_bars = bars_for(resolve_benchmark(record.ticker), hours)
        benchmark_returns = horizon_returns(bench_bars, anchor_index(bench_bars, record.decided_at, hours))
        replay = execution = None
        if _wants_replay(record) and _levels(record.plan, 1.0) is not None:
            splits = splits_for(record.ticker)
            factor = split_factor(splits, record.decided_at, hours) if splits is not None else None
            if factor is None:
                logger.warning("%s: split history unreadable — replays wait", record.run_id)
            elif not _scale_ok(sum(record.plan.entry_zone) / 2 / factor, bars, record.decided_at, hours):
                logger.warning("%s: plan levels and bars are on different price scales — no replay",
                               record.run_id)
            else:
                replay = replay_plan(record.plan, bars, record.decided_at, hours, factor)
                execution = execution_outcome(record, bars, bench_bars, hours, factor,
                                              prior_payload["execution_replay"] if prior_payload else None)
        paper = compute_paper(record, order_rows)
        computed = {
            "returns": returns.model_dump(mode="json"),
            "benchmark_returns": benchmark_returns.model_dump(mode="json"),
            "plan_replay": replay.model_dump(mode="json") if replay is not None else None,
            "execution_replay": execution.model_dump(mode="json") if execution is not None else None,
            "paper": paper.model_dump(mode="json") if paper is not None else None,
        }
        merged = _merge_payloads(computed, prior_payload)
        if merged == prior_payload or (prior_payload is None and not _has_content(merged)):
            skipped += 1  # nothing newly computable — idempotent re-run appends nothing
            continue
        outcome = OutcomeRecord.model_validate(
            {"run_id": record.run_id, "settled_at": to_utc_iso(now), **merged}
        )
        locked_append(
            outcomes_path, json.dumps(outcome.model_dump(mode="json"), ensure_ascii=False)
        )
        settled += 1
        append_log_line(
            log_path, to_utc_iso(now), session, record.run_id, "settled", _describe(merged)
        )

    return {
        "entrypoint": "settle",
        "date": slot_date.isoformat(),
        "session": session,
        "settled": settled,
        "skipped": skipped,
        "refresh_ok": refresh_ok,
        "refresh_error": refresh_error,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid date {value!r} — expected YYYY-MM-DD") from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline.settle",
        description="Settle step (slot step 0): adapter refresh + outcome backfill "
        "(specs/orchestrator.md).",
    )
    parser.add_argument("--session", required=True, choices=sorted(SESSIONS))
    parser.add_argument(
        "--date",
        type=_parse_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="slot date (default: today in the session timezone)",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    bars_fetcher: BarsFetcher | None = None,
    refresh_runner: RefreshRunner | None = None,
    clock: Clock = _utc_now,
) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr
    )
    try:
        config = load_config()
        summary = run_settle(
            config=config,
            session=args.session,
            slot_date=args.date,
            bars_fetcher=bars_fetcher,
            refresh_runner=refresh_runner,
            clock=clock,
        )
    except KeyboardInterrupt:
        print("settle: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        logger.debug("settle failure detail", exc_info=True)
        print(f"settle: {_one_line(exc)}", file=sys.stderr)
        return 1
    # The final stdout line is the JSON summary the orchestrator parses.
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

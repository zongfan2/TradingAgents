"""Settle step (``pipeline/settle.py``) — specs/orchestrator.md "Settle step
(0)" + the ledger contract's outcomes schema, fully offline.

The daily-bars fetcher, the adapter-refresh subprocess, and the clock are all
faked. Covers: the return-anchor semantics (pre-open, post-close, weekend
decisions; no lookahead through the injectable clock), horizon nulls until
computable with merge-on-refresh (a transient fetch failure never regresses a
settled horizon), the plan-replay matrix (entry never hit, stop first, target
first, same-bar ambiguous, strictly-after-decided_at bar eligibility, invalid
plan / SELL / HOLD ⇒ null), suffix-based benchmark resolution pinned to
``tradingagents``' benchmark_map, the paper join (dry-run ⇒ null; filled
close ⇒ realized P&L), idempotent re-runs appending nothing, ERROR-row and
cross-session skips, the adapter-refresh warn degrade (settle's only
subprocess — it never constructs a broker client), the settle log, and the
CLI. Every appended row is validated against the ``OutcomeRecord`` contract.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest

from pipeline import settle
from pipeline.config import PipelineConfig
from pipeline.contracts.ledger import OutcomeRecord

JUN1 = date(2026, 6, 1)  # a Monday; June = EDT, so NY close 16:00 = 20:00 UTC
NOW_LATE = datetime(2026, 6, 11, 0, 0, tzinfo=timezone.utc)  # bars usable thru Jun 10

#: Contract-valid BUY plan under replay: entry 100, stop 90, first target 110.
BUY_PLAN = {
    "action": "BUY",
    "conviction": 0.7,
    "add_intent": False,
    "add_rationale": None,
    "entry_zone": [99.0, 100.0],
    "stop": 90.0,
    "targets": [110.0, 120.0],
    "horizon_days": 5,
    "invalidation": "daily close below the weekly mid-band",
    "sizing": {"risk_pct": 1.0},
    "source_levels": "entry = daily BOLL mid, stop = below daily lower band",
}
SELL_PLAN = {
    "action": "SELL",
    "conviction": 0.6,
    "add_intent": False,
    "add_rationale": None,
    "entry_zone": [95.0, 97.0],
    "stop": None,
    "targets": None,
    "horizon_days": None,
    "invalidation": None,
    "sizing": None,
    "source_levels": None,
}


def make_config(tmp_path) -> PipelineConfig:
    return PipelineConfig(state_dir=tmp_path / "state")


def write_decision(
    config,
    *,
    ticker="NVDA",
    session="us",
    date_iso="2026-06-01",
    decided_at="2026-06-01T12:00:00Z",  # 08:00 New York — pre-open
    decision="HOLD",
    plan=None,
    plan_valid=False,
    n=1,
    arm="brief",
):
    """Append one contract-shaped decisions.jsonl row."""
    row = {
        "run_id": f"{date_iso}-{session}-{ticker}-{arm}-{n}",
        "pair_id": None,
        "date": date_iso,
        "session": session,
        "ticker": ticker,
        "arm": arm,
        "preset": "test",
        "trigger": "core",
        "catalyst_score": None,
        "macro_eval_verdict": "pass",
        "ticker_eval_verdict": "pass",
        "inputs": {"macro_brief": None, "ticker_brief": None, "pool": None, "config_digest": "d"},
        "decided_at": decided_at,
        "decision": decision,
        "plan": plan,
        "plan_valid": plan_valid,
    }
    path = config.ledger_dir / "decisions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    return row


def write_order(config, **fields):
    """Raw orders.jsonl fixture row (paper-join seeding)."""
    row = {
        "run_id": "2026-06-01-us-NVDA-brief-1",
        "written_at": "2026-06-01T14:00:00Z",
        "session": "us",
        "ticker": "NVDA",
        "kind": "submitted",
        "dry_run": False,
        "reason": None,
        "client_order_id": "2026-06-01-us-NVDA-entry",
        "order_kind": "bracket",
        "tif": "gtc",
        "qty": 10.0,
        "limit_price": 100.0,
        "stop_price": 90.0,
        "target_price": 110.0,
        "broker_status": None,
        "filled_avg_price": None,
        "filled_qty": None,
        **fields,
    }
    path = config.ledger_dir / "orders.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")
    return row


def bar(day, close, low=None, high=None, open_=None):
    open_ = close if open_ is None else open_
    low = min(close, open_) if low is None else low
    high = max(close, open_) if high is None else high
    return settle.DailyBar(
        date=day,
        open=open_,
        high=max(high, close, open_),
        low=min(low, close, open_),
        close=close,
    )


def weekday_bars(start, closes):
    """One bar per consecutive weekday from ``start`` (low = high = close)."""
    bars, day = [], start
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        bars.append(bar(day, close))
        day += timedelta(days=1)
    return bars


#: Jun 1, 2, 3, 4, 5, 8, 9, 10.
NVDA_BARS = weekday_bars(JUN1, [100.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0, 108.0])
SPY_BARS = weekday_bars(JUN1, [50.0, 51.0, 52.0, 53.0, 54.0, 55.0, 56.0, 57.0])


class FakeBars:
    """Injectable bars fetcher: symbol → series, honoring the date window."""

    def __init__(self, series):
        self.series = series
        self.calls = []

    def __call__(self, symbol, start, end):
        self.calls.append((symbol, start, end))
        return [b for b in self.series.get(symbol, []) if start <= b.date <= end]

    @property
    def symbols(self):
        return {symbol for symbol, _, _ in self.calls}


class FakeRefresh:
    """Injectable adapter-refresh subprocess boundary."""

    def __init__(self, returncode=0, stdout='{"entrypoint": "refresh", "errors": 0}\n', stderr="", exc=None):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.exc = exc
        self.calls = []

    def __call__(self, argv, timeout):
        self.calls.append((list(argv), timeout))
        if self.exc is not None:
            raise self.exc
        return self.returncode, self.stdout, self.stderr


def run(config, fetcher, *, session="us", now=NOW_LATE, refresh=None, slot_date=None):
    refresh = refresh or FakeRefresh()
    summary = settle.run_settle(
        config=config,
        session=session,
        slot_date=slot_date,
        bars_fetcher=fetcher,
        refresh_runner=refresh,
        clock=lambda: now,
    )
    return summary, refresh


def latest_outcome(config):
    """The current record: the greatest settled_at, a later row winning a
    tie (as read_latest_outcomes reads it)."""
    rows = read_outcomes(config)
    return max(enumerate(rows), key=lambda item: (item[1].settled_at, item[0]))[1]


def read_outcomes(config):
    """Every appended row, contract-validated, in physical order."""
    path = config.ledger_dir / "outcomes.jsonl"
    if not path.exists():
        return []
    return [
        OutcomeRecord.model_validate(json.loads(line))
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# Return anchor semantics (contract: d0 = first close at/after decided_at)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_pre_open_decision_anchors_to_same_day_close(tmp_path):
    config = make_config(tmp_path)
    write_decision(config)  # decided 08:00 NY, pre-open ⇒ d0 = Jun 1 (close 100)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    summary, refresh = run(config, fetcher, slot_date=JUN1)
    assert summary == {
        "entrypoint": "settle",
        "date": "2026-06-01",
        "session": "us",
        "settled": 1,
        "skipped": 0,
        "refresh_ok": True,
        "refresh_error": None,
    }
    assert len(refresh.calls) == 1
    (record,) = read_outcomes(config)
    assert record.run_id == "2026-06-01-us-NVDA-brief-1"
    assert record.returns.d1 == pytest.approx(102.0 / 100.0 - 1)
    assert record.returns.d5 == pytest.approx(106.0 / 100.0 - 1)
    assert record.returns.d20 is None  # horizon null until computable
    assert record.benchmark_returns.d1 == pytest.approx(51.0 / 50.0 - 1)
    assert record.benchmark_returns.d5 == pytest.approx(55.0 / 50.0 - 1)
    assert record.benchmark_returns.d20 is None
    assert record.plan_replay is None  # HOLD ⇒ null
    assert record.paper is None  # never executed ⇒ null


@pytest.mark.unit
def test_post_close_decision_anchors_to_next_trading_day(tmp_path):
    config = make_config(tmp_path)
    # 21:00 UTC = 17:00 New York — after the 16:00 close ⇒ d0 = Jun 2 (102).
    write_decision(config, decided_at="2026-06-01T21:00:00Z")
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.returns.d1 == pytest.approx(103.0 / 102.0 - 1)
    assert record.benchmark_returns.d1 == pytest.approx(52.0 / 51.0 - 1)


@pytest.mark.unit
def test_weekend_decision_anchors_to_monday(tmp_path):
    config = make_config(tmp_path)
    # Saturday decision (manual run) ⇒ d0 = Monday Jun 8 (close 106).
    write_decision(config, date_iso="2026-06-06", decided_at="2026-06-06T12:00:00Z")
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.run_id == "2026-06-06-us-NVDA-brief-1"
    assert record.returns.d1 == pytest.approx(107.0 / 106.0 - 1)
    assert record.returns.d5 is None  # only 2 bars after Jun 8 in the series


@pytest.mark.unit
def test_no_lookahead_a_bar_before_its_close_instant_is_unusable(tmp_path):
    config = make_config(tmp_path)
    write_decision(config)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    # 19:00 UTC on Jun 1: the decision day's session has not CLOSED yet (close
    # 20:00 UTC) — the fetcher's Jun 1 bar must not anchor anything.
    summary, _ = run(config, fetcher, now=datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc))
    assert summary["settled"] == 0
    assert summary["skipped"] == 1
    assert read_outcomes(config) == []


# ---------------------------------------------------------------------------
# Horizons fill in over re-runs; idempotent re-runs append nothing
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_horizons_fill_in_and_reruns_append_nothing(tmp_path):
    config = make_config(tmp_path)
    write_decision(config)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})

    # Day 2: only d1 computable.
    early = datetime(2026, 6, 3, 0, 0, tzinfo=timezone.utc)
    summary, _ = run(config, fetcher, now=early)
    assert summary["settled"] == 1
    (first,) = read_outcomes(config)
    assert first.returns.d1 == pytest.approx(0.02)
    assert first.returns.d5 is None

    # Idempotent re-run at the same instant: nothing newly computable.
    summary, _ = run(config, fetcher, now=early)
    assert (summary["settled"], summary["skipped"]) == (0, 1)
    assert len(read_outcomes(config)) == 1

    # A week later d5 becomes computable — one refreshed record appended,
    # d1 carried over; the current record is the greatest settled_at.
    summary, _ = run(config, fetcher, now=NOW_LATE)
    assert summary["settled"] == 1
    records = read_outcomes(config)
    assert len(records) == 2
    latest = max(records, key=lambda r: r.settled_at)
    assert latest.returns.d1 == pytest.approx(0.02)
    assert latest.returns.d5 == pytest.approx(0.06)
    assert latest.returns.d20 is None

    # A transient fetch failure (no bars at all) must not regress the settled
    # horizons into nulls: computed nulls merge with the stored record.
    summary, _ = run(config, FakeBars({}), now=NOW_LATE)
    assert (summary["settled"], summary["skipped"]) == (0, 1)
    assert len(read_outcomes(config)) == 2


@pytest.mark.unit
def test_fully_settled_records_skip_the_bars_fetch(tmp_path):
    """Once a stored record can never change (all horizons on both series,
    terminal replay, final paper) the settle loop must not refetch its ticker
    or benchmark bars — otherwise every historical row refetches on every
    slot and yfinance call volume grows without bound."""
    config = make_config(tmp_path / "terminal")
    write_decision(config)  # HOLD, never executed ⇒ replay/paper stay null forever
    outcome = {
        "run_id": "2026-06-01-us-NVDA-brief-1",
        "settled_at": "2026-07-01T00:00:00Z",
        "returns": {"d1": 0.01, "d5": 0.02, "d20": 0.03},
        "benchmark_returns": {"d1": 0.0, "d5": 0.0, "d20": 0.0},
        "plan_replay": None,
        "paper": None,
    }
    with open(config.ledger_dir / "outcomes.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(outcome) + "\n")
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    summary, _ = run(config, fetcher, now=datetime(2026, 7, 10, tzinfo=timezone.utc))
    assert (summary["settled"], summary["skipped"]) == (0, 1)
    assert fetcher.calls == []  # neither ticker nor benchmark refetched
    assert len(read_outcomes(config)) == 1

    # An entered-but-unexited replay is NOT terminal (the exit scan is
    # unbounded), so that record still fetches.
    config = make_config(tmp_path / "pending")
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    pending = {
        **outcome,
        "plan_replay": {
            "entry_hit": True, "stop_hit_first": False, "target_hit_first": False,
            "ambiguous": False, "realized_rr": None,
        },
    }
    with open(config.ledger_dir / "outcomes.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(pending) + "\n")
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher, now=datetime(2026, 7, 10, tzinfo=timezone.utc))
    assert fetcher.calls  # exit still pending ⇒ bars fetched again


@pytest.mark.unit
@pytest.mark.parametrize("case", ["unfilled-entry", "sell-close", "open-legs", "partial-canceled",
                                  "filled-without-qty", "legs-outsell", "legs-outsell-open-paper"])
def test_a_live_run_whose_paper_can_never_appear_is_final(tmp_path, case, caplog):
    """A live run whose entry was canceled unfilled, or a SELL run whose only
    live order is the close (its P&L is the BUY run's), can never carry paper:
    the row is final once everything else is, never re-read on every slot.
    An open position, or a canceled entry that did fill in part, keeps
    settling. Legs that sold more shares than the entry bought (a split while
    held) never give paper either — legs only add fills — so that row is
    final too, not re-read and warned about on every slot (review 4aac27d)."""
    config = make_config(tmp_path)
    write_decision(config)  # HOLD-shaped record: only the paper rule is in play
    if case == "unfilled-entry":
        write_order(config, broker_status="accepted")
        write_order(config, kind="refresh", order_kind=None, written_at="2026-06-02T14:00:00Z",
                    broker_status="canceled", filled_qty=0.0)
    elif case == "sell-close":
        write_order(config, client_order_id="2026-06-01-us-NVDA-close-1", order_kind="close", tif="day",
                    broker_status="accepted")
    elif case == "open-legs":
        cid, run_id = _write_entry(config, date_iso="2026-06-01", entry_at="2026-06-01T18:00:00Z",
                                   entry_price=100.0, entry_qty=10.0)
        _write_leg(config, cid, run_id, "stop", written_at="2026-06-02T13:00:00Z", status="held")
    elif case == "partial-canceled":
        write_order(config, broker_status="accepted")
        write_order(config, kind="refresh", order_kind=None, written_at="2026-06-02T14:00:00Z",
                    broker_status="canceled", filled_qty=4.0, filled_avg_price=100.0)
    elif case in ("legs-outsell", "legs-outsell-open-paper"):
        cid, run_id = _write_entry(config, date_iso="2026-06-01", entry_at="2026-06-01T18:00:00Z",
                                   entry_price=100.0, entry_qty=10.0)
        if case == "legs-outsell-open-paper":  # review round 1: 2 shares stopped out before the split
            _write_leg(config, cid, run_id, "stop", written_at="2026-06-02T15:00:00Z",
                       status="partially_filled", price=95.0, qty=2.0)
        _write_leg(config, cid, run_id, "target", written_at="2026-06-03T13:00:00Z", status="filled",
                   price=13.75, qty=64.0)
    else:  # review round 1 F2: a submit answered "filled" records no quantity
        write_order(config, broker_status="filled")
    outcome = {
        "run_id": "2026-06-01-us-NVDA-brief-1",
        "settled_at": "2026-07-01T00:00:00Z",
        "returns": {"d1": 0.01, "d5": 0.02, "d20": 0.03},
        "benchmark_returns": {"d1": 0.0, "d5": 0.0, "d20": 0.0},
        "plan_replay": None,
        "paper": {"realized_pnl": -10.0, "closed": False} if case == "legs-outsell-open-paper" else None,
    }
    with open(config.ledger_dir / "outcomes.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(outcome) + "\n")
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    with caplog.at_level(logging.WARNING, logger="pipeline.settle"):
        run(config, fetcher, now=datetime(2026, 7, 10, tzinfo=timezone.utc))
    if case in ("unfilled-entry", "sell-close", "legs-outsell", "legs-outsell-open-paper"):
        assert fetcher.calls == []
        assert "exited more shares" not in caplog.text  # never recomputed, never re-warned
    else:
        assert fetcher.calls  # a position exists: its exit is still to come


@pytest.mark.unit
def test_paper_counts_a_canceled_entrys_partial_fill(tmp_path):
    """A SELL canceled a partly filled entry: the filled shares are a position
    and its close realizes them."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_order(config, broker_status="accepted")
    write_order(config, kind="refresh", order_kind=None, written_at="2026-06-01T18:00:00Z",
                broker_status="canceled", filled_qty=4.0, filled_avg_price=100.0)
    close = {"run_id": "2026-06-02-us-NVDA-brief-1", "client_order_id": "2026-06-02-us-NVDA-close-1"}
    write_order(config, order_kind="close", tif="day", written_at="2026-06-02T15:00:00Z", **close)
    write_order(config, kind="refresh", order_kind=None, written_at="2026-06-02T20:30:00Z", broker_status="filled",
                filled_avg_price=105.0, filled_qty=4.0, **close)
    run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}))
    (record,) = read_outcomes(config)
    assert record.paper.realized_pnl == pytest.approx(20.0) and record.paper.closed is True


# ---------------------------------------------------------------------------
# Plan replay matrix (BUY + plan_valid only; bars strictly after decided_at)
# ---------------------------------------------------------------------------


def buy_decision(config, **overrides):
    return write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True, **overrides)


def replay_of(config, bars, *, now=NOW_LATE):
    fetcher = FakeBars({"NVDA": bars, "SPY": SPY_BARS})
    run(config, fetcher, now=now)
    (record,) = read_outcomes(config)
    return record.plan_replay


@pytest.mark.unit
def test_replay_entry_never_hit_within_horizon(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    # Lows stay above entry_zone[1]=100 through the horizon window (d0=Jun 1 +
    # 5 trading days = Jun 8); the Jun 9 crash is BEYOND the window and must
    # not count as an entry.
    bars = weekday_bars(JUN1, [101.0, 102.0, 103.0, 104.0, 105.0, 106.0]) + [
        bar(date(2026, 6, 9), 60.0, low=50.0)
    ]
    replay = replay_of(config, bars)
    assert replay is not None
    assert replay.entry_hit is False
    assert replay.stop_hit_first is False
    assert replay.target_hit_first is False
    assert replay.ambiguous is False
    assert replay.realized_rr is None


@pytest.mark.unit
def test_replay_entry_undetermined_until_window_elapses(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    bars = weekday_bars(JUN1, [101.0, 102.0, 103.0, 104.0, 105.0, 106.0])  # no touch
    fetcher = FakeBars({"NVDA": bars, "SPY": SPY_BARS})
    # Only 3 of the 5+1 entry-window bars have printed and none touched the
    # zone: entry_hit is UNDETERMINED — the replay must stay null (the
    # contract's null-until-computable posture) instead of asserting false,
    # which would deflate entry-hit-rate denominators for recent runs.
    run(config, fetcher, now=datetime(2026, 6, 4, 0, 0, tzinfo=timezone.utc))
    (record,) = read_outcomes(config)
    assert record.plan_replay is None
    assert record.returns.d1 is not None  # returns still settle
    # Once the whole window has elapsed, the no-entry verdict lands and the
    # merge advances the stored null replay.
    run(config, fetcher, now=NOW_LATE)
    latest = latest_outcome(config)
    assert latest.plan_replay is not None
    assert latest.plan_replay.entry_hit is False


@pytest.mark.unit
def test_replay_stop_first(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    bars = [
        bar(JUN1, 101.0, low=99.0),  # entry hit (low ≤ 100) — pre-open decision
        bar(date(2026, 6, 2), 95.0, low=89.0, high=100.0),  # stop 90 touched first
        bar(date(2026, 6, 3), 120.0, high=125.0),  # later target touch is irrelevant
    ]
    replay = replay_of(config, bars)
    assert replay.entry_hit is True
    assert replay.stop_hit_first is True
    assert replay.target_hit_first is False
    assert replay.ambiguous is False
    # realized_rr = (exit − entry) / (entry − stop) = (90 − 100) / (100 − 90)
    assert replay.realized_rr == pytest.approx(-1.0)


@pytest.mark.unit
def test_replay_target_first_and_entry_bar_never_exits(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    bars = [
        # Entry bar's own high crosses the target — first-touch ordering runs
        # on SUBSEQUENT bars only, so this must not resolve the exit.
        bar(JUN1, 101.0, low=99.0, high=115.0),
        bar(date(2026, 6, 2), 108.0, low=95.0, high=111.0),  # target 110 touched
    ]
    replay = replay_of(config, bars)
    assert replay.entry_hit is True
    assert replay.target_hit_first is True
    assert replay.stop_hit_first is False
    assert replay.ambiguous is False
    assert replay.realized_rr == pytest.approx((110.0 - 100.0) / (100.0 - 90.0))


@pytest.mark.unit
def test_replay_same_bar_both_touched_is_ambiguous(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    bars = [
        bar(JUN1, 101.0, low=99.0),
        bar(date(2026, 6, 2), 100.0, low=89.0, high=111.0),  # stop AND target
    ]
    replay = replay_of(config, bars)
    assert replay.entry_hit is True
    assert replay.ambiguous is True
    assert replay.stop_hit_first is False
    assert replay.target_hit_first is False
    assert replay.realized_rr is None  # excluded from R:R aggregates


@pytest.mark.unit
def test_replay_entered_but_no_exit_yet_keeps_rr_null(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    bars = [
        bar(JUN1, 101.0, low=99.0),
        bar(date(2026, 6, 2), 102.0, low=95.0, high=105.0),  # neither level touched
    ]
    replay = replay_of(config, bars)
    assert replay.entry_hit is True
    assert replay.stop_hit_first is False
    assert replay.target_hit_first is False
    assert replay.ambiguous is False
    assert replay.realized_rr is None


@pytest.mark.unit
def test_replay_never_regresses_on_a_partial_bars_fetch(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    full = [
        bar(JUN1, 101.0, low=99.0),
        bar(date(2026, 6, 2), 95.0, low=89.0, high=100.0),  # stop-first resolved
    ]
    run(config, FakeBars({"NVDA": full, "SPY": SPY_BARS}))
    (record,) = read_outcomes(config)
    assert record.plan_replay.stop_hit_first is True

    # A later run whose fetch drops the exit bar computes a merely-entered
    # replay — the stored resolved replay must win and nothing is appended.
    summary, _ = run(config, FakeBars({"NVDA": full[:1], "SPY": SPY_BARS}))
    assert summary["settled"] == 0
    assert len(read_outcomes(config)) == 1


@pytest.mark.unit
def test_replay_null_for_invalid_plan_sell_and_hold(tmp_path):
    # Invalid plan: the decision stands as an opinion; the plan never replays.
    config = make_config(tmp_path / "invalid")
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=False)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.plan_replay is None
    assert record.returns.d1 is not None  # returns still settle

    # SELL: replay is BUY-only.
    config = make_config(tmp_path / "sell")
    write_decision(config, decision="SELL", plan=SELL_PLAN, plan_valid=True)
    run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}))
    (record,) = read_outcomes(config)
    assert record.plan_replay is None

    # HOLD is covered by test_pre_open_decision_anchors_to_same_day_close.


@pytest.mark.unit
def test_replay_excludes_the_bar_containing_decided_at(tmp_path):
    config = make_config(tmp_path)
    # 15:00 UTC = 11:00 New York — mid-session. The Jun 1 bar contains the
    # decision instant: its low touching the entry zone must NOT count (bars
    # strictly after decided_at), while the SAME day's close still anchors the
    # returns (the close is in the decision's future).
    buy_decision(config, decided_at="2026-06-01T15:00:00Z")
    bars = weekday_bars(JUN1, [101.0, 102.0, 103.0, 104.0, 105.0, 106.0])
    bars[0] = bar(JUN1, 101.0, low=99.0)  # entry touch on the decision day only
    fetcher = FakeBars({"NVDA": bars, "SPY": SPY_BARS})
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.plan_replay.entry_hit is False
    assert record.returns.d1 == pytest.approx(102.0 / 101.0 - 1)


# ---------------------------------------------------------------------------
# Split scale (2026-11-20: SNDK's 8:1 split turned a +1.44 R target into a
# −1.0 R stop once Yahoo's bars were adjusted and the plan's were not)
# ---------------------------------------------------------------------------

#: The ledger's 2026-10-26 SNDK plan, decided pre-open on JUN1 here.
SPLIT_PLAN = {**BUY_PLAN, "entry_zone": [1210.0, 1240.0], "stop": 1145.0, "targets": [1377.1, 1441.09],
              "horizon_days": 10}
#: Yahoo's series after the 8:1 split: every earlier bar divided by 8 (raw ≈
#: 1255, 1305, 1405), and no bar at all from the split day on.
SPLIT_BARS = [
    bar(JUN1, 156.95, low=153.62, high=160.98, open_=156.49),
    bar(date(2026, 6, 2), 163.10, low=157.38, high=164.50, open_=158.49),
    bar(date(2026, 6, 3), 175.60, low=167.98, high=176.06, open_=169.57),
]
SPLIT_DAY = date(2026, 6, 8)


def split_run(config, splits, *, bars=SPLIT_BARS, now=NOW_LATE):
    fetcher = FakeBars({"NVDA": bars, "SPY": SPY_BARS})
    summary = settle.run_settle(config=config, session="us", bars_fetcher=fetcher, refresh_runner=FakeRefresh(),
                                clock=lambda: now, splits_fetcher=lambda symbol, start, end: splits)
    return summary, latest_outcome(config)


@pytest.mark.unit
def test_a_split_after_the_decision_puts_the_plan_on_the_bars_scale(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    _summary, record = split_run(config, [(SPLIT_DAY, 8.0)])
    assert record.plan_replay.target_hit_first is True
    assert record.plan_replay.realized_rr == pytest.approx((1377.1 - 1240.0) / (1240.0 - 1145.0))
    execution = record.execution_replay
    # It opened at 156.49 × 8 ≈ 1252, above the limit, and filled at 1240 on the way down (the live
    # order filled at 1239.34); the target printed two sessions later.
    assert execution.entry_filled and execution.fill_price == pytest.approx(1240.0)
    assert execution.target_hit_first is True
    assert execution.realized_rr == pytest.approx((1377.1 - 1240.0) / (1240.0 - 1145.0))
    assert record.returns.d1 == pytest.approx(163.10 / 156.95 - 1)  # returns are scale-free


@pytest.mark.unit
def test_the_split_scale_corrects_a_stored_replay_of_the_wrong_scale(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    wrong = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-06-05T00:00:00Z",
             "returns": {"d1": None, "d5": None, "d20": None},
             "benchmark_returns": {"d1": None, "d5": None, "d20": None},
             "plan_replay": {"entry_hit": True, "stop_hit_first": True, "target_hit_first": False,
                             "ambiguous": False, "realized_rr": -1.0},
             "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(wrong) + "\n", encoding="utf-8")
    _summary, record = split_run(config, [(SPLIT_DAY, 8.0)])
    assert record.plan_replay.target_hit_first is True and record.plan_replay.realized_rr > 0


@pytest.mark.unit
def test_an_unreadable_split_history_or_a_scale_mismatch_computes_no_replay(tmp_path, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="pipeline.settle")
    config = make_config(tmp_path / "unknown")
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    _summary, record = split_run(config, None)  # the split history could not be read
    assert record.plan_replay is None and record.execution_replay is None
    assert record.returns.d1 is not None  # returns never wait on splits
    assert "split history unreadable" in caplog.text

    config = make_config(tmp_path / "unlisted")  # adjusted bars, the split not listed (yet)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    _summary, record = split_run(config, [])
    assert record.plan_replay is None and record.execution_replay is None
    assert "different price scales" in caplog.text


@pytest.mark.unit
def test_split_factor_counts_splits_effective_after_the_decision():
    hours = settle.market_hours("NVDA")
    pre_open = datetime(2026, 6, 8, 12, 0, tzinfo=timezone.utc)  # 08:00 New York on the split day
    after_open = datetime(2026, 6, 8, 15, 0, tzinfo=timezone.utc)
    splits = [(date(2026, 6, 1), 2.0), (SPLIT_DAY, 8.0), (date(2026, 6, 15), 0.5)]
    assert settle.split_factor(splits, pre_open, hours) == pytest.approx(8.0 * 0.5)
    assert settle.split_factor(splits, after_open, hours) == pytest.approx(0.5)
    assert settle.split_factor([], pre_open, hours) == 1.0


@pytest.mark.unit
def test_the_default_splits_fetcher_reads_splits_on_priceless_rows(monkeypatch):
    import sys
    import types

    import pandas as pd

    class FakeTicker:
        frames = {}

        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            assert kwargs["actions"] is True
            frame = self.frames[self.symbol]
            if isinstance(frame, Exception):
                raise frame
            return frame

    index = pd.to_datetime(["2026-11-19", "2026-11-20"]).tz_localize("America/New_York")
    FakeTicker.frames = {
        "SNDK": pd.DataFrame({"Open": [101.4, float("nan")], "Stock Splits": [0.0, 8.0]}, index=index),
        "NVDA": pd.DataFrame({"Open": [1.0, 2.0], "Stock Splits": [0.0, 0.0]}, index=index),
        "EMPTY": pd.DataFrame(),
        "DOWN": RuntimeError("rate limited"),
    }
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=FakeTicker))
    window = (date(2026, 11, 1), date(2026, 11, 28))
    assert settle.default_splits_fetcher("SNDK", *window) == [(date(2026, 11, 20), 8.0)]
    assert settle.default_splits_fetcher("NVDA", *window) == []
    assert settle.default_splits_fetcher("EMPTY", *window) is None
    assert settle.default_splits_fetcher("DOWN", *window) is None


# ---------------------------------------------------------------------------
# Execution replay: the adapter's one-session order, S8a, fill, bracket
# (BUY_PLAN: zone 99–100, stop 90, target 110; decided 08:00 NY on JUN1)
# ---------------------------------------------------------------------------


def execution_of(config, bars, *, now=NOW_LATE):
    run(config, FakeBars({"NVDA": bars, "SPY": SPY_BARS}), now=now)
    return latest_outcome(config)


@pytest.mark.unit
def test_execution_replay_skips_a_session_opening_below_the_entry_zone(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    record = execution_of(config, [bar(JUN1, 99.0, open_=97.9, high=111.0),  # 97.9 < 99 × 0.99
                                   bar(date(2026, 6, 2), 112.0, high=113.0)])
    execution = record.execution_replay
    assert execution.below_entry_zone and not execution.entry_filled and execution.realized_rr is None
    assert record.plan_replay.entry_hit  # the plan replay has no S8a


@pytest.mark.unit
def test_execution_replay_orders_for_one_session_only(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    record = execution_of(config, [bar(JUN1, 103.0, low=101.0, open_=102.0),  # never down to 100
                                   bar(date(2026, 6, 2), 99.5, low=99.0),  # the order was canceled
                                   bar(date(2026, 6, 3), 111.0, high=112.0)])
    assert not record.execution_replay.entry_filled and not record.execution_replay.below_entry_zone
    assert record.plan_replay.target_hit_first  # the plan replay waits horizon_days for its entry


@pytest.mark.unit
def test_execution_replay_fills_at_the_open_and_its_stop_is_live_that_day(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    record = execution_of(config, [bar(JUN1, 92.0, low=89.0, open_=99.5)])
    execution = record.execution_replay
    assert execution.fill_price == pytest.approx(99.5) and execution.stop_hit_first
    assert execution.realized_rr == pytest.approx((90.0 - 99.5) / 10.0)
    assert record.plan_replay.stop_hit_first is False  # the plan replay never exits on its entry bar


@pytest.mark.unit
def test_execution_replay_limit_fill_with_a_target_touch_that_day_is_ambiguous(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    record = execution_of(config, [bar(JUN1, 104.0, low=99.8, high=111.0, open_=105.0)])
    execution = record.execution_replay
    assert execution.fill_price == pytest.approx(100.0) and execution.ambiguous
    assert execution.realized_rr is None


@pytest.mark.unit
def test_execution_replay_exits_a_gap_through_a_level_at_the_open(tmp_path):
    config = make_config(tmp_path / "down")
    buy_decision(config)
    record = execution_of(config, [bar(JUN1, 100.0, low=99.0, open_=100.0),
                                   bar(date(2026, 6, 2), 84.0, open_=85.0, high=86.0)])
    assert record.execution_replay.stop_hit_first
    assert record.execution_replay.realized_rr == pytest.approx((85.0 - 100.0) / 10.0)  # worse than −1 R
    assert record.plan_replay.realized_rr == pytest.approx(-1.0)  # the plan replay exits at the level

    config = make_config(tmp_path / "up")
    buy_decision(config)
    record = execution_of(config, [bar(JUN1, 100.0, low=99.0, open_=100.0),
                                   bar(date(2026, 6, 2), 114.0, open_=113.0, low=112.0)])
    assert record.execution_replay.target_hit_first
    assert record.execution_replay.realized_rr == pytest.approx((113.0 - 100.0) / 10.0)


@pytest.mark.unit
def test_execution_replay_waits_for_its_exit_and_never_moves_backwards(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    entered = [bar(JUN1, 101.0, low=99.0, open_=100.0)]
    record = execution_of(config, entered, now=datetime(2026, 6, 2, 0, 0, tzinfo=timezone.utc))
    assert record.execution_replay.entry_filled and record.execution_replay.realized_rr is None
    resolved = entered + [bar(date(2026, 6, 2), 108.0, low=95.0, high=111.0)]
    record = execution_of(config, resolved)
    assert record.execution_replay.target_hit_first
    run(config, FakeBars({"NVDA": entered, "SPY": SPY_BARS}))  # a partial fetch: no regression
    latest = latest_outcome(config)
    assert latest.execution_replay.target_hit_first


@pytest.mark.unit
def test_execution_replay_is_buy_only(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="SELL", plan=SELL_PLAN, plan_valid=True)
    record = execution_of(config, NVDA_BARS)
    assert record.execution_replay is None


@pytest.mark.unit
def test_a_record_settled_before_the_execution_replay_backfills_it_once(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    legacy = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-07-01T00:00:00Z",
              "returns": {"d1": 0.01, "d5": 0.02, "d20": 0.03},
              "benchmark_returns": {"d1": 0.0, "d5": 0.0, "d20": 0.0},
              "plan_replay": {"entry_hit": False, "stop_hit_first": False, "target_hit_first": False,
                              "ambiguous": False, "realized_rr": None},
              "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    later = datetime(2026, 7, 10, tzinfo=timezone.utc)
    above = weekday_bars(JUN1, [101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0])  # never down to 100
    fetcher = FakeBars({"NVDA": above, "SPY": SPY_BARS})
    run(config, fetcher, now=later)
    assert fetcher.calls  # fetched once for the backfill
    latest = latest_outcome(config)
    assert latest.execution_replay is not None and not latest.execution_replay.entry_filled
    assert latest.returns.d20 == pytest.approx(0.03)  # the stored horizons are kept
    again = FakeBars({"NVDA": above, "SPY": SPY_BARS})
    run(config, again, now=later)
    assert again.calls == []  # terminal now: never refetched


@pytest.mark.unit
def test_each_symbol_is_read_once_from_the_earliest_start_it_needs(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    buy_decision(config, date_iso="2026-06-03", decided_at="2026-06-03T12:00:00Z")
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    assert sorted(fetcher.calls) == [("NVDA", date(2026, 5, 25), date(2026, 6, 12)),
                                     ("SPY", date(2026, 5, 25), date(2026, 6, 12))]
    assert len(read_outcomes(config)) == 2


@pytest.mark.unit
def test_a_malformed_plan_valid_buy_settles_its_returns_and_never_stops_the_run(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan={**BUY_PLAN, "entry_zone": None}, plan_valid=True)
    write_decision(config, ticker="NVDA", date_iso="2026-06-02", decided_at="2026-06-02T12:00:00Z")
    summary, _ = run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}))
    assert summary["settled"] == 2
    bad = next(r for r in read_outcomes(config) if r.run_id.startswith("2026-06-01"))
    assert bad.plan_replay is None and bad.execution_replay is None and bad.returns.d1 is not None


@pytest.mark.unit
@pytest.mark.parametrize(("ratio", "plan"), [
    (2.0, BUY_PLAN), (1.5, BUY_PLAN), (1.25, BUY_PLAN), (0.8, BUY_PLAN),
    # the mid 9.4 % under the 101 close — still plan-valid — and a 5:4 split
    (1.25, {**BUY_PLAN, "entry_zone": [91.0, 92.0], "stop": 85.0, "targets": [100.0, 110.0]}),
])
def test_an_unlisted_small_split_is_caught_by_the_scale_check(tmp_path, ratio, plan):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=plan, plan_valid=True)
    raw = [bar(date(2026, 5, 29), 101.0, low=100.5, high=101.5),  # the close the validator saw
           bar(JUN1, 101.0, low=99.0, high=102.0, open_=101.0), bar(date(2026, 6, 2), 112.0, high=113.0)]
    adjusted = [bar(b.date, b.close / ratio, low=b.low / ratio, high=b.high / ratio, open_=b.open / ratio)
                for b in raw]
    _summary, record = split_run(config, [], bars=adjusted)
    assert record.plan_replay is None and record.execution_replay is None
    if plan is BUY_PLAN:
        config = make_config(tmp_path / "listed")
        write_decision(config, decision="BUY", plan=plan, plan_valid=True)
        _summary, record = split_run(config, [(date(2026, 6, 3), ratio)], bars=adjusted)
        assert record.plan_replay.target_hit_first and record.execution_replay.target_hit_first


@pytest.mark.unit
def test_the_orders_session_is_never_moved_to_a_later_bar(tmp_path):
    config = make_config(tmp_path / "hole")  # NVDA printed Jun 3 and 4, not Jun 1: a vendor hole may heal
    buy_decision(config)
    late = [bar(date(2026, 6, 3), 100.0, low=99.0, open_=100.0), bar(date(2026, 6, 4), 112.0, high=113.0)]
    record = execution_of(config, late)
    assert record.execution_replay.session_unread  # SPY traded Jun 1: unknown, never guessed
    assert record.plan_replay.target_hit_first  # the plan replay's window spans the gap
    healed = [bar(JUN1, 101.0, low=99.5, open_=100.0)] + late  # the vendor repaired Jun 1
    record = execution_of(config, healed, now=datetime(2026, 6, 12, tzinfo=timezone.utc))
    assert record.execution_replay.entry_filled and record.execution_replay.fill_price == pytest.approx(100.0)

    config = make_config(tmp_path / "early")  # review round 16: a hole with SPY only 2 sessions on waits
    buy_decision(config)
    run(config, FakeBars({"NVDA": late, "SPY": SPY_BARS[:3]}), now=datetime(2026, 6, 4, tzinfo=timezone.utc))
    assert latest_outcome(config).execution_replay is None

    config = make_config(tmp_path / "suspended")  # SPY traded Jun 1, NVDA did not: unread
    buy_decision(config)
    later = weekday_bars(date(2026, 6, 2), [104.0, 105.0, 106.0, 107.0, 108.0])
    record = execution_of(config, later)
    assert record.execution_replay.session_unread and not record.execution_replay.entry_filled

    config = make_config(tmp_path / "pending")  # no NVDA bar yet at all: the session's bar may follow
    buy_decision(config)
    run(config, FakeBars({"NVDA": [bar(date(2026, 5, 29), 101.0)], "SPY": SPY_BARS[:3]}))
    assert latest_outcome(config).execution_replay is None
    run(config, FakeBars({"NVDA": [bar(date(2026, 5, 29), 101.0)], "SPY": SPY_BARS}),  # SPY 7 sessions on
        now=datetime(2026, 6, 12, tzinfo=timezone.utc))
    assert latest_outcome(config).execution_replay.session_unread  # a delisting: bounded, then final

    config = make_config(tmp_path / "benchmark-gap")  # SPY's series misses Jun 1; NVDA's bar proves it
    buy_decision(config)
    nvda = [bar(JUN1, 103.0, low=101.0, open_=102.0), bar(date(2026, 6, 2), 99.5, low=99.0)]
    run(config, FakeBars({"NVDA": nvda, "SPY": SPY_BARS[1:]}))
    (record,) = read_outcomes(config)
    assert not record.execution_replay.entry_filled  # judged on Jun 1, not filled on Jun 2
    config = make_config(tmp_path / "benchmark-gap-fill")
    buy_decision(config)
    run(config, FakeBars({"NVDA": [bar(JUN1, 103.0, low=99.5, open_=102.0)], "SPY": SPY_BARS[1:]}))
    (record,) = read_outcomes(config)
    assert record.execution_replay.fill_price == pytest.approx(100.0)  # replayed on Jun 1 as it traded

    config = make_config(tmp_path / "no-calendar")  # a pre-open run's session is its own date
    buy_decision(config)
    run(config, FakeBars({"NVDA": nvda, "SPY": []}))
    (record,) = read_outcomes(config)
    assert not record.execution_replay.entry_filled and record.plan_replay is not None

    config = make_config(tmp_path / "stale-calendar")  # SPY's series ends before the decision
    buy_decision(config)
    stale = [bar(date(2026, 5, 28), 49.0), bar(date(2026, 5, 29), 50.0)]
    run(config, FakeBars({"NVDA": late, "SPY": stale}))
    (record,) = read_outcomes(config)
    assert record.execution_replay is None  # never filled on NVDA's Jun 3 bar


@pytest.mark.unit
def test_the_replays_use_split_only_prices_and_the_returns_the_adjusted_close(tmp_path):
    """A later dividend lowers every earlier adjusted price; the replays must
    not see it (2026-11-28: a 10-16 MSFT target became a stop on re-settle)."""
    config = make_config(tmp_path)
    buy_decision(config)
    bars = [settle.DailyBar(JUN1, 100.0, 101.0, 99.5, 100.5, adj_close=99.5),
            settle.DailyBar(date(2026, 6, 2), 104.0, 110.0, 103.0, 109.0, adj_close=107.9)]
    record = execution_of(config, bars)
    assert record.plan_replay.target_hit_first and record.execution_replay.target_hit_first  # high 110 = target
    assert record.returns.d1 == pytest.approx(107.9 / 99.5 - 1)


@pytest.mark.unit
def test_a_replay_stored_on_the_right_scale_is_never_demoted_on_a_split(tmp_path):
    """A replay stored on the right scale keeps the never-backwards rule, so
    a truncated fetch cannot demote it."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    _summary, record = split_run(config, [(SPLIT_DAY, 8.0)])
    assert record.plan_replay.target_hit_first and record.execution_replay.target_hit_first
    _summary, latest = split_run(config, [(SPLIT_DAY, 8.0)], bars=SPLIT_BARS[:2])  # the exit bar dropped
    assert latest.plan_replay.target_hit_first and latest.execution_replay.target_hit_first


@pytest.mark.unit
def test_a_legacy_replay_on_the_right_scale_survives_its_backfill(tmp_path):
    """A row replayed before the bars were split-adjusted is on the right
    scale already and is kept through its backfill."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    right = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-06-03T00:00:00Z",
             "returns": {"d1": None, "d5": None, "d20": None},
             "benchmark_returns": {"d1": None, "d5": None, "d20": None},
             "plan_replay": {"entry_hit": True, "stop_hit_first": False, "target_hit_first": False,
                             "ambiguous": False, "realized_rr": None},  # entered, as after Jun 1–2
             "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(right) + "\n", encoding="utf-8")
    _summary, record = split_run(config, [(SPLIT_DAY, 8.0)], bars=SPLIT_BARS[:2])  # a truncated fetch
    assert record.plan_replay.entry_hit is True and record.plan_replay.stop_hit_first is False


@pytest.mark.unit
@pytest.mark.parametrize("bars", [
    [],  # the bars read failed while the splits read succeeded
    [b for b in SPLIT_BARS if b.date != JUN1]  # the entry bar missing from a gapped read
    + [bar(d.date, 170.0, low=168.0, high=171.0, open_=169.0) for d in weekday_bars(date(2026, 6, 4), [0.0] * 10)],
])
def test_a_failed_or_gapped_read_never_clears_a_right_legacy_replay(tmp_path, bars):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    right = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-06-04T00:00:00Z",
             "returns": {"d1": 0.039, "d5": None, "d20": None},
             "benchmark_returns": {"d1": 0.02, "d5": None, "d20": None},
             "plan_replay": {"entry_hit": True, "stop_hit_first": False, "target_hit_first": True,
                             "ambiguous": False, "realized_rr": (1377.1 - 1240.0) / (1240.0 - 1145.0)},
             "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(right) + "\n", encoding="utf-8")
    later = datetime(2026, 6, 20, tzinfo=timezone.utc)
    _summary, record = split_run(config, [(SPLIT_DAY, 8.0)], bars=bars, now=later)
    assert record.plan_replay.target_hit_first is True


@pytest.mark.unit
@pytest.mark.parametrize("legacy", [False, True])
def test_a_true_stop_first_survives_a_truncated_fetch_after_a_split(tmp_path, legacy):
    """Review rounds 4 and 7: a right-scale stop-first after a forward split
    equals what unscaled levels give (−1 R); nothing second-guesses a stored
    replay, so the never-backwards rule holds for a legacy row too."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    stopped = [bar(JUN1, 156.0, low=154.0, high=158.0, open_=157.0),  # fills at the 155 limit
               bar(date(2026, 6, 2), 150.0, low=148.0, high=156.0, open_=155.0),
               bar(date(2026, 6, 3), 140.0, low=139.0, high=149.0, open_=146.0)]  # stop 143.1 touched
    if legacy:
        row = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-06-04T00:00:00Z",
               "returns": {"d1": None, "d5": None, "d20": None},
               "benchmark_returns": {"d1": None, "d5": None, "d20": None},
               "plan_replay": {"entry_hit": True, "stop_hit_first": True, "target_hit_first": False,
                               "ambiguous": False, "realized_rr": -1.0},
               "paper": None}
        (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    else:
        _summary, record = split_run(config, [(SPLIT_DAY, 8.0)], bars=stopped)
        assert record.plan_replay.stop_hit_first and record.plan_replay.realized_rr == pytest.approx(-1.0)
    _summary, latest = split_run(config, [(SPLIT_DAY, 8.0)], bars=stopped[:2])  # the stop bar dropped
    assert latest.plan_replay.stop_hit_first and latest.plan_replay.realized_rr == pytest.approx(-1.0)


@pytest.mark.unit
def test_a_stored_replay_is_kept_while_the_scale_is_unverified(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    _summary, record = split_run(config, [(SPLIT_DAY, 8.0)])
    stored = record.plan_replay
    _summary, latest = split_run(config, [])  # the split no longer listed: the scale check fails
    assert latest.plan_replay == stored


@pytest.mark.unit
def test_a_run_on_a_market_holiday_places_no_order(tmp_path, caplog):
    """2026-09-07 (Labor Day) and the cn holidays of 09-25 and 10-01 had BUY
    runs: the adapter's market-day guard places nothing, so the order is
    never replayed on the next session, however that session trades."""
    import logging

    caplog.set_level(logging.WARNING, logger="pipeline.settle")
    config = make_config(tmp_path / "soon")
    buy_decision(config, date_iso="2026-05-30", decided_at="2026-05-30T12:00:00Z")  # a Saturday
    run(config, FakeBars({"NVDA": [bar(JUN1, 99.5, low=99.0, open_=99.8)], "SPY": SPY_BARS[:3]}))
    record = latest_outcome(config)
    assert record.execution_replay is None  # SPY printed fewer than 5 sessions since: waits
    assert "2026-05-30-us-NVDA-brief-1: no market session on 2026-05-30 yet" in caplog.text

    config = make_config(tmp_path / "short-ticker")  # SPY 8 sessions on, NVDA only 1: the calendar decides
    buy_decision(config, date_iso="2026-05-30", decided_at="2026-05-30T12:00:00Z")
    record = execution_of(config, [bar(JUN1, 99.5, low=99.0, open_=99.8)])
    assert not record.execution_replay.entry_filled and not record.execution_replay.session_unread

    config = make_config(tmp_path / "settled")
    buy_decision(config, date_iso="2026-05-30", decided_at="2026-05-30T12:00:00Z")
    record = execution_of(config, [bar(JUN1, 99.5, low=99.0, open_=99.8)] + NVDA_BARS[1:])
    assert record.execution_replay.session_closed and not record.execution_replay.entry_filled
    assert "2026-05-30-us-NVDA-brief-1: no market session on 2026-05-30 after 5 sessions" in caplog.text


@pytest.mark.unit
def test_an_unknown_execution_replay_never_keeps_a_finished_row_open(tmp_path, caplog):
    """Review rounds 2, 8, 10 and 11: an execution replay that cannot be
    known (here NVDA has no bar for its order session) is stored as
    session_unread, which is final once returns and plan replay are."""
    import logging

    caplog.set_level(logging.WARNING, logger="pipeline.settle")
    config = make_config(tmp_path)
    buy_decision(config)
    nvda = weekday_bars(date(2026, 6, 2), [101.0 + i for i in range(25)])  # never down to 100; no Jun 1 bar
    spy = weekday_bars(JUN1, [50.0 + i for i in range(26)])
    late = datetime(2026, 7, 10, tzinfo=timezone.utc)
    run(config, FakeBars({"NVDA": nvda, "SPY": spy}), now=late)
    latest = latest_outcome(config)
    assert latest.execution_replay.session_unread and latest.returns.d20 is not None
    assert "2026-06-01-us-NVDA-brief-1: no NVDA bar on 2026-06-01" in caplog.text
    again = FakeBars({"NVDA": nvda, "SPY": spy})
    run(config, again, now=late + timedelta(days=5))
    assert again.calls == []  # final after its recheck window: never re-read


@pytest.mark.unit
def test_the_order_session_after_the_open_holds_against_holes_and_late_records(tmp_path):
    """Review round 10: a closed-day run decided after its nominal open
    places nothing; a post-open run takes the first session either series
    shows; a record decided days after its date replays the session after
    its decision instead of nothing."""
    config = make_config(tmp_path / "closed-day")
    buy_decision(config, date_iso="2026-05-30", decided_at="2026-05-30T15:00:00Z")  # a Saturday, 11:00 NY
    record = execution_of(config, [bar(JUN1, 99.5, low=99.0, open_=99.8)] + NVDA_BARS[1:])
    assert not record.execution_replay.entry_filled  # never the Jun 1 fill

    config = make_config(tmp_path / "benchmark-hole")
    buy_decision(config, decided_at="2026-06-01T15:00:00Z")
    nvda = [bar(JUN1, 101.0, low=99.0), bar(date(2026, 6, 2), 103.0, low=101.0, open_=102.0),
            bar(date(2026, 6, 3), 100.0, low=99.0, open_=100.5)]
    spy = [b for b in SPY_BARS if b.date != date(2026, 6, 2)]
    run(config, FakeBars({"NVDA": nvda, "SPY": spy}))
    (record,) = read_outcomes(config)
    assert not record.execution_replay.entry_filled  # judged on Jun 2, which NVDA printed

    for name, spy in (("no-calendar", []), ("stale-calendar", [bar(date(2026, 5, 29), 50.0)])):
        config = make_config(tmp_path / name)  # post-open; NVDA lacks Jun 2, and Jun 3 would fill
        buy_decision(config, decided_at="2026-06-01T15:00:00Z")
        nvda = [bar(JUN1, 101.0, low=100.5), bar(date(2026, 6, 3), 100.0, low=99.0, open_=100.5)]
        run(config, FakeBars({"NVDA": nvda, "SPY": spy}))
        assert latest_outcome(config).execution_replay is None, name  # waits for the calendar

    config = make_config(tmp_path / "pinned")  # review round 13: a re-read missing Jun 2 everywhere
    buy_decision(config, decided_at="2026-06-01T15:00:00Z")
    nvda = [bar(JUN1, 101.0, low=100.5), bar(date(2026, 6, 2), 103.0, low=101.0, open_=102.0),
            bar(date(2026, 6, 3), 100.0, low=99.0, open_=100.0)]
    run(config, FakeBars({"NVDA": nvda, "SPY": SPY_BARS}), now=datetime(2026, 6, 4, tzinfo=timezone.utc))
    assert latest_outcome(config).execution_replay.session_date == date(2026, 6, 2)
    holed = [b for b in nvda if b.date != date(2026, 6, 2)]
    run(config, FakeBars({"NVDA": holed, "SPY": [b for b in SPY_BARS if b.date != date(2026, 6, 2)]}))
    pinned = latest_outcome(config).execution_replay
    assert pinned.session_date == date(2026, 6, 2) and not pinned.entry_filled  # never a Jun 3 fill

    config = make_config(tmp_path / "late-record")
    buy_decision(config, decided_at="2026-06-03T15:00:00Z")  # dated Jun 1, decided Jun 3 mid-session
    nvda = [bar(JUN1, 101.0), bar(date(2026, 6, 2), 102.0), bar(date(2026, 6, 3), 101.0),
            bar(date(2026, 6, 4), 100.0, low=99.0, open_=100.5)]
    run(config, FakeBars({"NVDA": nvda, "SPY": SPY_BARS}))
    (record,) = read_outcomes(config)
    assert record.execution_replay.fill_price == pytest.approx(100.0)  # the Jun 4 session


@pytest.mark.unit
def test_a_failed_split_read_during_the_backfill_is_retried_not_frozen(tmp_path):
    """Review round 11: a legacy row whose backfill read finds the splits
    unreadable is appended (its returns moved) with no replays computed;
    it must stay open, so the next readable run corrects its wrong-scale
    plan replay and adds the execution replay."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=SPLIT_PLAN, plan_valid=True)
    wrong = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-06-05T00:00:00Z",
             "returns": {"d1": 0.0391, "d5": None, "d20": None},  # float noise against today's 163.10/156.95
             "benchmark_returns": {"d1": None, "d5": None, "d20": None},
             "plan_replay": {"entry_hit": True, "stop_hit_first": True, "target_hit_first": False,
                             "ambiguous": False, "realized_rr": -1.0},
             "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(wrong) + "\n", encoding="utf-8")
    _summary, record = split_run(config, None)
    assert record.plan_replay.stop_hit_first and record.execution_replay is None  # kept, not computed
    _summary, record = split_run(config, [(SPLIT_DAY, 8.0)])
    assert record.plan_replay.target_hit_first and record.execution_replay.target_hit_first


@pytest.mark.unit
def test_a_legacy_row_with_an_unread_session_is_final_after_its_backfill(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config)
    nvda = weekday_bars(date(2026, 6, 2), [101.0 + i for i in range(25)])  # no Jun 1 bar
    spy = weekday_bars(JUN1, [50.0 + i for i in range(26)])
    late = datetime(2026, 7, 10, tzinfo=timezone.utc)
    run(config, FakeBars({"NVDA": nvda, "SPY": spy}), now=late)
    settled = latest_outcome(config).model_dump(mode="json")
    legacy = {key: value for key, value in settled.items() if key != "execution_replay"}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    first = FakeBars({"NVDA": nvda, "SPY": spy})
    run(config, first, now=late)
    assert first.calls  # the backfill read
    assert latest_outcome(config).execution_replay.session_unread
    again = FakeBars({"NVDA": nvda, "SPY": spy})
    run(config, again, now=late + timedelta(days=5))
    assert again.calls == []


@pytest.mark.unit
def test_an_unread_session_on_a_backfill_is_rechecked_before_it_is_final(tmp_path):
    """Review round 17: the backfill reads a weeks-old legacy row once; a
    vendor hole in that read must not freeze session_unread — it is re-read
    for UNREAD_RECHECK_SLOT_DAYS, healed if the bar returns, final if not."""
    config = make_config(tmp_path)
    buy_decision(config)
    full = weekday_bars(JUN1, [101.0 + i for i in range(25)])
    full[0] = bar(JUN1, 100.5, low=99.5, open_=100.2)  # the session fills at the 100 limit
    holed = full[1:]
    spy = weekday_bars(JUN1, [50.0 + i for i in range(26)])
    legacy = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-07-01T00:00:00Z",
              "returns": {"d1": 101.0 / 100.5 - 1, "d5": None, "d20": None},
              "benchmark_returns": {"d1": None, "d5": None, "d20": None},
              "plan_replay": None, "paper": None}
    day0 = datetime(2026, 7, 10, tzinfo=timezone.utc)
    for name, healed in (("healed", True), ("final", False)):
        config = make_config(tmp_path / name)
        buy_decision(config)
        (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        run(config, FakeBars({"NVDA": holed, "SPY": spy}), now=day0)
        assert latest_outcome(config).execution_replay.session_unread
        second = FakeBars({"NVDA": full if healed else holed, "SPY": spy})
        run(config, second, now=day0 + timedelta(days=1))
        assert second.calls  # still re-read the day after
        if healed:
            assert latest_outcome(config).execution_replay.fill_price == pytest.approx(100.0)
        else:
            third = FakeBars({"NVDA": holed, "SPY": spy})
            run(config, third, now=day0 + timedelta(days=5))  # Friday to Wednesday: 3 weekdays
            assert third.calls == []  # unchanged: final


@pytest.mark.unit
@pytest.mark.parametrize("seconds", [-5, 5])
@pytest.mark.parametrize("slot", [datetime(2026, 7, 10, 9, 30, tzinfo=timezone.utc),  # 05:30 New York
                                  datetime(2026, 7, 11, 0, 30, tzinfo=timezone.utc)])  # Fri 20:30 New York
def test_a_friday_unread_verdict_is_rechecked_on_the_next_slots_whatever_the_jitter(tmp_path, seconds, slot):
    """Review rounds 18-20: slots run on the session's weekdays; a Friday
    verdict seen ~72 h later on Monday must still be re-read, on Monday and
    Tuesday — for an evening slot too (the next UTC day), and for a us-session
    name on an exchange ahead of New York (BHP.AX, Sydney's Saturday)."""
    for ticker, bench, decided in (("NVDA", "SPY", "2026-06-01T12:00:00Z"),  # 08:00 New York
                                   ("BHP.AX", "^AXJO", "2026-05-31T22:00:00Z")):  # 08:00 Sydney
        config = make_config(tmp_path / ticker)
        buy_decision(config, ticker=ticker, decided_at=decided)
        holed = weekday_bars(date(2026, 6, 2), [101.0 + i for i in range(25)])
        spy = weekday_bars(JUN1, [50.0 + i for i in range(26)])
        friday = slot
        run(config, FakeBars({ticker: holed, bench: spy}), now=friday)
        assert latest_outcome(config).execution_replay.session_unread, ticker
        for days in (3, 4):  # Monday, Tuesday
            reread = FakeBars({ticker: holed, bench: spy})
            run(config, reread, now=friday + timedelta(days=days, seconds=seconds))
            assert reread.calls, (ticker, days)
        final = FakeBars({ticker: holed, bench: spy})
        run(config, final, now=friday + timedelta(days=5, seconds=seconds))  # Wednesday
        assert final.calls == [], ticker


@pytest.mark.unit
@pytest.mark.parametrize(("ticker", "session", "bench", "rereads", "final"), [
    ("NVDA", "us", "SPY", (date(2026, 11, 27), date(2026, 11, 30)), date(2026, 12, 1)),  # no slot on Thanksgiving
    ("600519.SS", "cn", "000001.SS", (date(2026, 11, 26), date(2026, 11, 27)), date(2026, 11, 30)),
])
def test_the_rechecks_count_the_session_s_own_slot_days(tmp_path, ticker, session, bench, rereads, final):
    """A verdict of Wed 11-25 is re-read on two slots before it is final."""
    config = make_config(tmp_path)
    buy_decision(config, ticker=ticker, session=session, decided_at="2026-06-01T00:30:00Z")
    holed = weekday_bars(date(2026, 6, 2), [101.0 + i for i in range(25)])
    benchmark = weekday_bars(JUN1, [50.0 + i for i in range(26)])

    def reads(day):
        bars = FakeBars({ticker: holed, bench: benchmark})
        run(config, bars, session=session, now=datetime(day.year, day.month, day.day, 10, 30, tzinfo=timezone.utc))
        return bars.calls

    assert reads(date(2026, 11, 25)) and latest_outcome(config).execution_replay.session_unread
    assert all(reads(day) for day in rereads)
    assert reads(final) == []


@pytest.mark.unit
def test_a_closed_day_verdict_on_a_backfill_is_rechecked_too(tmp_path):
    """Review round 21: a date-wide vendor hole in the one backfill read must
    not record a real session as closed for good."""
    config = make_config(tmp_path)
    buy_decision(config)
    nvda = weekday_bars(JUN1, [101.0 + i for i in range(25)])
    nvda[0] = bar(JUN1, 100.5, low=99.5, open_=100.2)  # the session fills at the 100 limit
    spy = weekday_bars(JUN1, [50.0 + i for i in range(26)])
    legacy = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-07-01T00:00:00Z",
              "returns": {"d1": None, "d5": None, "d20": None},
              "benchmark_returns": {"d1": None, "d5": None, "d20": None},
              "plan_replay": None, "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    friday = datetime(2026, 7, 10, 9, 30, tzinfo=timezone.utc)
    run(config, FakeBars({"NVDA": nvda[1:], "SPY": spy[1:]}), now=friday)  # Jun 1 missing everywhere
    assert latest_outcome(config).execution_replay.session_closed
    healed = FakeBars({"NVDA": nvda, "SPY": spy})
    run(config, healed, now=friday + timedelta(days=3))  # Monday
    assert healed.calls and latest_outcome(config).execution_replay.fill_price == pytest.approx(100.0)


@pytest.mark.unit
def test_a_closed_day_verdict_for_a_post_open_run_heals_onto_the_next_session(tmp_path):
    """Review round 22 (case 1): a run decided after its date's open, whose
    backfill read missed the date in both series, is recorded closed; a
    healed recheck must replay it on the next session, not keep the closed
    verdict because its own date cannot be replayed from a daily bar."""
    config = make_config(tmp_path)
    buy_decision(config, decided_at="2026-06-01T15:00:00Z")  # 11:00 New York
    nvda = weekday_bars(JUN1, [101.0 + i for i in range(25)])
    nvda[1] = bar(date(2026, 6, 2), 100.5, low=99.5, open_=100.2)  # Jun 2 fills at the 100 limit
    spy = weekday_bars(JUN1, [50.0 + i for i in range(26)])
    legacy = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-07-01T00:00:00Z",
              "returns": {"d1": None, "d5": None, "d20": None},
              "benchmark_returns": {"d1": None, "d5": None, "d20": None},
              "plan_replay": None, "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    friday = datetime(2026, 7, 10, 9, 30, tzinfo=timezone.utc)
    run(config, FakeBars({"NVDA": nvda[1:], "SPY": spy[1:]}), now=friday)  # Jun 1 missing everywhere
    closed = latest_outcome(config).execution_replay
    assert closed.session_closed and closed.session_date == JUN1
    run(config, FakeBars({"NVDA": nvda, "SPY": spy}), now=friday + timedelta(days=3))  # Monday, healed
    healed = latest_outcome(config).execution_replay
    assert not healed.session_closed and healed.session_date == date(2026, 6, 2)
    assert healed.fill_price == pytest.approx(100.0)


@pytest.mark.unit
def test_a_closed_day_verdict_becomes_unread_when_only_the_benchmark_bar_returns(tmp_path):
    """Review round 22 (case 2): the benchmark showing the date on a recheck
    proves the market traded it; the ticker still missing it is unread, not
    a closed day a fill rate would leave out."""
    config = make_config(tmp_path)
    buy_decision(config)  # decided before Jun 1's open
    nvda = weekday_bars(JUN1, [101.0 + i for i in range(25)])
    spy = weekday_bars(JUN1, [50.0 + i for i in range(26)])
    legacy = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-07-01T00:00:00Z",
              "returns": {"d1": None, "d5": None, "d20": None},
              "benchmark_returns": {"d1": None, "d5": None, "d20": None},
              "plan_replay": None, "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    friday = datetime(2026, 7, 10, 9, 30, tzinfo=timezone.utc)
    run(config, FakeBars({"NVDA": nvda[1:], "SPY": spy[1:]}), now=friday)  # Jun 1 missing everywhere
    assert latest_outcome(config).execution_replay.session_closed
    run(config, FakeBars({"NVDA": nvda[1:], "SPY": spy}), now=friday + timedelta(days=3))  # SPY's Jun 1 back
    unread = latest_outcome(config).execution_replay
    assert unread.session_unread and not unread.session_closed and unread.session_date == JUN1


@pytest.mark.unit
def test_a_gapped_read_never_rewrites_a_stored_execution_replay(tmp_path):
    """Review round 9: an S8a skip stored on one read must not become a
    gap-inferred plain unfilled on a later read that lacks the session."""
    config = make_config(tmp_path)
    buy_decision(config)
    record = execution_of(config, [bar(JUN1, 99.0, open_=97.9, high=99.5)] + NVDA_BARS[1:],
                          now=datetime(2026, 6, 5, tzinfo=timezone.utc))
    assert record.execution_replay.below_entry_zone
    summary, _ = run(config, FakeBars({"NVDA": NVDA_BARS[1:], "SPY": SPY_BARS}))
    latest = latest_outcome(config)
    assert latest.execution_replay.below_entry_zone


@pytest.mark.unit
def test_a_decision_during_a_session_replays_the_next_sessions_order(tmp_path):
    config = make_config(tmp_path)
    buy_decision(config, decided_at="2026-06-01T15:00:00Z")  # 11:00 New York
    record = execution_of(config, [bar(JUN1, 101.0, low=99.0, open_=101.0),
                                   bar(date(2026, 6, 2), 103.0, low=102.0, open_=102.5)])
    assert not record.execution_replay.entry_filled  # Jun 2 never reached 100; Jun 1's touch predates it


@pytest.mark.unit
def test_the_default_bars_fetcher_reads_split_only_ohlc_and_the_adjusted_close(monkeypatch):
    import sys
    import types

    import pandas as pd

    seen = {}

    class FakeTicker:
        def __init__(self, symbol):
            pass

        def history(self, **kwargs):
            seen.update(kwargs)
            index = pd.to_datetime(["2026-11-18", "2026-11-19"]).tz_localize("America/New_York")
            return pd.DataFrame({"Open": [1.0, float("nan")], "High": [2.0, 2.0], "Low": [0.5, 0.5],
                                 "Close": [1.5, 1.5], "Adj Close": [1.4, 1.4]}, index=index)

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=FakeTicker))
    bars = settle.default_bars_fetcher("MSFT", date(2026, 11, 1), date(2026, 11, 28))
    assert seen["auto_adjust"] is False
    assert bars == [settle.DailyBar(date(2026, 11, 18), 1.0, 2.0, 0.5, 1.5, adj_close=1.4)]


@pytest.mark.unit
def test_the_default_read_is_one_history_call_per_symbol(tmp_path, monkeypatch):
    """Review round 14: bars and splits come from one history read per
    symbol, so a run never pays twice nor mixes two vendor states."""
    import sys
    import types

    import pandas as pd

    calls = []

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            calls.append(self.symbol)
            assert kwargs["auto_adjust"] is False and kwargs["actions"] is True
            days = pd.to_datetime([b.date for b in NVDA_BARS]).tz_localize("America/New_York")
            closes = [b.close for b in NVDA_BARS]
            return pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": closes,
                                 "Adj Close": closes, "Stock Splits": [0.0] * len(closes)}, index=days)

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=FakeTicker))
    config = make_config(tmp_path)
    buy_decision(config)
    settle.run_settle(config=config, session="us", refresh_runner=FakeRefresh(), clock=lambda: NOW_LATE)
    assert sorted(calls) == ["NVDA", "SPY"]
    assert latest_outcome(config).execution_replay is not None


@pytest.mark.unit
def test_a_malformed_history_costs_one_symbol_never_the_run(tmp_path, monkeypatch):
    import sys
    import types

    import pandas as pd

    days = pd.to_datetime([b.date for b in NVDA_BARS]).tz_localize("America/New_York")
    closes = [b.close for b in NVDA_BARS]

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            splits = ["bad"] * len(closes) if self.symbol == "NVDA" else [0.0] * len(closes)
            return pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": closes,
                                 "Adj Close": closes, "Stock Splits": splits}, index=days)

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=FakeTicker))
    bars, splits = settle.default_bars_and_splits("NVDA", JUN1, date(2026, 6, 12))
    assert len(bars) == len(NVDA_BARS) and splits is None  # the bars survive a bad splits column
    config = make_config(tmp_path)
    buy_decision(config)
    buy_decision(config, ticker="AAPL")
    summary = settle.run_settle(config=config, session="us", refresh_runner=FakeRefresh(), clock=lambda: NOW_LATE)
    assert summary["settled"] == 2  # both rows settle; NVDA's replays wait for a readable split history


@pytest.mark.unit
def test_an_unparsable_bars_frame_never_becomes_an_unread_session(tmp_path, monkeypatch):
    """Review round 16: NVDA's prices fail to parse while its splits read
    fine; the empty series is no evidence, so a legacy row that is final on
    everything else gets no execution replay and stays open for a good read."""
    import sys
    import types

    import pandas as pd

    later = weekday_bars(JUN1, [100.0 + i for i in range(26)])
    days = pd.to_datetime([b.date for b in later]).tz_localize("America/New_York")
    closes = [b.close for b in later]

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            opens = ["bad"] * len(closes) if self.symbol == "NVDA" else closes
            return pd.DataFrame({"Open": opens, "High": closes, "Low": closes, "Close": closes,
                                 "Adj Close": closes, "Stock Splits": [0.0] * len(closes)}, index=days)

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=FakeTicker))
    config = make_config(tmp_path)
    buy_decision(config)
    legacy = {"run_id": "2026-06-01-us-NVDA-brief-1", "settled_at": "2026-07-01T00:00:00Z",
              "returns": {"d1": 0.01, "d5": 0.02, "d20": 0.03},
              "benchmark_returns": {"d1": 0.0, "d5": 0.0, "d20": 0.0},
              "plan_replay": {"entry_hit": False, "stop_hit_first": False, "target_hit_first": False,
                              "ambiguous": False, "realized_rr": None},
              "paper": None}
    (config.ledger_dir / "outcomes.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    late = datetime(2026, 7, 10, tzinfo=timezone.utc)
    settle.run_settle(config=config, session="us", refresh_runner=FakeRefresh(), clock=lambda: late)
    assert latest_outcome(config).execution_replay is None
    payload = settle._outcome_payload(latest_outcome(config))
    assert not settle._fully_settled(settle.load_decision_records(config.ledger_dir)[0], payload, [])


@pytest.mark.unit
def test_a_bar_without_an_adjusted_close_is_kept_on_its_close(monkeypatch, caplog):
    import logging
    import sys
    import types

    import pandas as pd

    caplog.set_level(logging.WARNING, logger="pipeline.settle")
    index = pd.to_datetime(["2026-11-18", "2026-11-19"]).tz_localize("America/New_York")
    frames = {
        "GAP": pd.DataFrame({"Open": [1.0, 1.1], "High": [2.0, 2.0], "Low": [0.5, 0.5], "Close": [1.5, 1.6],
                             "Adj Close": [1.4, float("nan")]}, index=index),
        "NOCOL": pd.DataFrame({"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5]}, index=index[:1]),
    }

    class FakeTicker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            return frames[self.symbol]

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=FakeTicker))
    gap = settle.default_bars_fetcher("GAP", date(2026, 11, 1), date(2026, 11, 28))
    assert [b.adj_close for b in gap] == [None, None] and all(b.no_returns for b in gap)
    assert settle.horizon_returns(gap, 0) == settle.HorizonReturns()  # never re-based: no returns this read
    nocol = settle.default_bars_fetcher("NOCOL", date(2026, 11, 1), date(2026, 11, 28))
    assert nocol == [settle.DailyBar(date(2026, 11, 18), 1.0, 2.0, 0.5, 1.5, no_returns=True)]
    assert "lack an Adj Close on some row" in caplog.text


@pytest.mark.unit
def test_an_open_fill_at_or_below_the_stop_exits_at_the_fill(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan={**BUY_PLAN, "stop": 98.5}, plan_valid=True)
    record = execution_of(config, [bar(JUN1, 99.0, low=98.0, open_=98.2)])  # 98.2 ≥ 99 × 0.99
    execution = record.execution_replay
    assert execution.entry_filled and execution.stop_hit_first
    assert execution.fill_price == pytest.approx(98.2) and execution.realized_rr == pytest.approx(0.0)


@pytest.mark.unit
@pytest.mark.parametrize("fields", [
    {"entry_filled": False, "below_entry_zone": False, "fill_price": 100.0},
    {"entry_filled": True, "below_entry_zone": True, "fill_price": 100.0},
    {"entry_filled": True, "below_entry_zone": False},
    {"entry_filled": True, "below_entry_zone": False, "fill_price": 100.0, "stop_hit_first": True},
    {"entry_filled": True, "below_entry_zone": False, "fill_price": 100.0, "realized_rr": 1.0},
    {"entry_filled": True, "below_entry_zone": False, "fill_price": 100.0, "stop_hit_first": True,
     "ambiguous": True, "realized_rr": -1.0},
    {"entry_filled": False, "below_entry_zone": True, "session_unread": True},
    {"entry_filled": True, "below_entry_zone": False, "fill_price": 100.0, "session_closed": True},
    {"entry_filled": False, "below_entry_zone": False, "session_unread": True, "session_closed": True},
])
def test_the_execution_replay_contract_rejects_inconsistent_rows(fields):
    from pydantic import ValidationError

    from pipeline.contracts.ledger import ExecutionReplay

    base = {"session_date": "2026-06-01", "stop_hit_first": False, "target_hit_first": False, "ambiguous": False}
    ExecutionReplay.model_validate({**base, "entry_filled": False, "below_entry_zone": False})  # the base is valid
    with pytest.raises(ValidationError):
        ExecutionReplay.model_validate({**base, **fields})
    with pytest.raises(ValidationError):  # the session date is required, under its own name
        ExecutionReplay.model_validate({"stop_hit_first": False, "target_hit_first": False, "ambiguous": False,
                                        "entry_filled": False, "below_entry_zone": False})
    with pytest.raises(ValidationError):
        ExecutionReplay.model_validate({**base, "session": "2026-06-01", "entry_filled": False,
                                        "below_entry_zone": False})


# ---------------------------------------------------------------------------
# Benchmark resolution (suffix map, benchmark's own calendar)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_benchmark_per_suffix_on_the_cn_session(tmp_path):
    config = make_config(tmp_path)
    # 01:00 UTC = 09:00 Hong Kong / Shanghai — pre-open for both markets.
    write_decision(
        config, ticker="0700.HK", session="cn", decided_at="2026-06-01T01:00:00Z"
    )
    write_decision(
        config, ticker="600519.SS", session="cn", decided_at="2026-06-01T01:00:00Z"
    )
    fetcher = FakeBars(
        {
            "0700.HK": weekday_bars(JUN1, [500.0, 510.0]),
            "^HSI": weekday_bars(JUN1, [25000.0, 25250.0]),
            "600519.SS": weekday_bars(JUN1, [1400.0, 1414.0]),
            "000001.SS": weekday_bars(JUN1, [3000.0, 3060.0]),
        }
    )
    summary, _ = run(config, fetcher, session="cn", now=datetime(2026, 6, 3, tzinfo=timezone.utc))
    assert summary["settled"] == 2
    assert fetcher.symbols == {"0700.HK", "^HSI", "600519.SS", "000001.SS"}
    by_run = {record.run_id: record for record in read_outcomes(config)}
    hk = by_run["2026-06-01-cn-0700.HK-brief-1"]
    assert hk.returns.d1 == pytest.approx(510.0 / 500.0 - 1)
    assert hk.benchmark_returns.d1 == pytest.approx(25250.0 / 25000.0 - 1)
    ss = by_run["2026-06-01-cn-600519.SS-brief-1"]
    assert ss.returns.d1 == pytest.approx(1414.0 / 1400.0 - 1)
    assert ss.benchmark_returns.d1 == pytest.approx(3060.0 / 3000.0 - 1)


@pytest.mark.unit
def test_us_ticker_benchmarks_against_spy(tmp_path):
    config = make_config(tmp_path)
    write_decision(config)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    assert "SPY" in fetcher.symbols


@pytest.mark.unit
def test_benchmark_map_mirrors_tradingagents_default_config():
    """The settle map is a reimplementation (pipeline modules never import the
    heavy package at module scope) — drift against the source of truth is a
    contract break for the A/B aggregates."""
    from tradingagents.default_config import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["benchmark_map"] == settle.BENCHMARK_MAP
    assert settle.resolve_benchmark("NVDA") == "SPY"
    assert settle.resolve_benchmark("0700.HK") == "^HSI"
    assert settle.resolve_benchmark("600519.SS") == "000001.SS"
    assert settle.resolve_benchmark("000625.SZ") == "399001.SZ"
    assert settle.resolve_benchmark("BRK.B") == "SPY"  # unknown suffix ⇒ US default


@pytest.mark.unit
def test_market_hours_cover_every_benchmark_map_suffix():
    """The New York fallback on a BENCHMARK_MAP suffix would let a post-close
    decision anchor to an already-elapsed close (lookahead): the real close
    would map to a future NY instant. Every mapped market needs its own hours."""
    for suffix in settle.BENCHMARK_MAP:
        if suffix:
            assert settle.market_hours(f"XXX{suffix}") is settle._MARKET_HOURS[suffix]
    assert settle.market_hours("NVDA") is settle._DEFAULT_MARKET_HOURS


@pytest.mark.unit
def test_tokyo_post_close_decision_anchors_to_next_day(tmp_path):
    config = make_config(tmp_path)
    # 07:00 UTC = 16:00 JST — after the 15:30 Tokyo close. Under a New York
    # fallback that day's already-elapsed close would map to 20:00 UTC and
    # anchor d0 BEFORE decided_at; with Tokyo hours d0 = Jun 2 (close 102).
    write_decision(config, ticker="7203.T", decided_at="2026-06-01T07:00:00Z")
    fetcher = FakeBars(
        {
            "7203.T": weekday_bars(JUN1, [100.0, 102.0, 103.0]),
            "^N225": weekday_bars(JUN1, [30000.0, 30300.0, 30600.0]),
        }
    )
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.returns.d1 == pytest.approx(103.0 / 102.0 - 1)
    assert record.benchmark_returns.d1 == pytest.approx(30600.0 / 30300.0 - 1)
    assert "^N225" in fetcher.symbols


# ---------------------------------------------------------------------------
# Paper block (orders.jsonl join)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_paper_is_null_for_dry_run_rows(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_order(config, dry_run=True)  # would-place row only — never executed
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.paper is None


@pytest.mark.unit
def test_paper_realizes_pnl_from_filled_close(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_order(config, broker_status="accepted")  # live entry submitted
    write_order(  # entry filled @ 100 × 10 (refresh row, latest written_at wins)
        config,
        kind="refresh",
        order_kind=None,
        written_at="2026-06-01T18:00:00Z",
        broker_status="filled",
        filled_avg_price=100.0,
        filled_qty=10.0,
    )
    # The close was submitted under a later SELL run's id — the join still
    # realizes this position's P&L at the ticker level.
    close_common = {
        "run_id": "2026-06-02-us-NVDA-brief-1",
        "client_order_id": "2026-06-02-us-NVDA-close-1",
        "order_kind": "close",
        "tif": "day",
        "limit_price": 110.0,
        "stop_price": None,
        "target_price": None,
    }
    write_order(config, written_at="2026-06-02T15:00:00Z", **close_common)
    write_order(
        config,
        kind="refresh",
        written_at="2026-06-02T20:30:00Z",
        broker_status="filled",
        filled_avg_price=110.0,
        filled_qty=10.0,
        **{**close_common, "order_kind": None},
    )
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.paper is not None
    assert record.paper.realized_pnl == pytest.approx((110.0 - 100.0) * 10.0)
    assert record.paper.closed is True


@pytest.mark.unit
def test_paper_partial_close_realizes_partial_pnl_and_stays_open(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_order(config, broker_status="accepted")
    write_order(
        config,
        kind="refresh",
        order_kind=None,
        written_at="2026-06-01T18:00:00Z",
        broker_status="filled",
        filled_avg_price=100.0,
        filled_qty=10.0,
    )
    write_order(  # expired DAY close with a 4-share partial fill
        config,
        kind="refresh",
        order_kind=None,
        run_id="2026-06-02-us-NVDA-brief-1",
        client_order_id="2026-06-02-us-NVDA-close-1",
        written_at="2026-06-02T20:30:00Z",
        broker_status="expired",
        filled_avg_price=110.0,
        filled_qty=4.0,
    )
    # A refresh row alone is not order state — seed its submitted row too.
    write_order(
        config,
        run_id="2026-06-02-us-NVDA-brief-1",
        client_order_id="2026-06-02-us-NVDA-close-1",
        order_kind="close",
        tif="day",
        written_at="2026-06-02T15:00:00Z",
    )
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.paper.realized_pnl == pytest.approx((110.0 - 100.0) * 4.0)
    assert record.paper.closed is False


@pytest.mark.unit
def test_paper_is_null_while_nothing_is_closed(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_order(config, broker_status="accepted")  # live, but no fill evidence yet
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    (record,) = read_outcomes(config)
    assert record.paper is None


def _write_round_trip(config, *, date_iso, entry_at, entry_price, entry_qty,
                      close_date, close_at, close_price, close_qty,
                      close_status="filled"):
    """One live NVDA round trip: entry submitted+filled on ``date_iso``, close
    submitted under a later run's id (ticker-level close attribution)."""
    entry_cid = f"{date_iso}-us-NVDA-entry"
    run_id = f"{date_iso}-us-NVDA-brief-1"
    write_order(config, run_id=run_id, client_order_id=entry_cid,
                written_at=f"{date_iso}T14:00:00Z", broker_status="accepted")
    write_order(config, run_id=run_id, client_order_id=entry_cid,
                kind="refresh", order_kind=None,
                written_at=entry_at, broker_status="filled",
                filled_avg_price=entry_price, filled_qty=entry_qty)
    close_cid = f"{close_date}-us-NVDA-close-1"
    close_run = f"{close_date}-us-NVDA-brief-1"
    write_order(config, run_id=close_run, client_order_id=close_cid,
                order_kind="close", tif="day", written_at=f"{close_date}T15:00:00Z",
                limit_price=close_price, stop_price=None, target_price=None)
    write_order(config, run_id=close_run, client_order_id=close_cid,
                kind="refresh", order_kind=None, written_at=close_at,
                broker_status=close_status,
                filled_avg_price=close_price, filled_qty=close_qty)


@pytest.mark.unit
def test_paper_attributes_each_round_trip_to_its_own_entry(tmp_path):
    """A later re-entry on the same ticker (a new date — entries are never
    re-submitted) must not rewrite an older run's realized P&L: each record
    settles against ITS OWN date's entry, not the ticker's latest fill."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_decision(config, date_iso="2026-06-10", decided_at="2026-06-10T12:00:00Z",
                   decision="BUY", plan=BUY_PLAN, plan_valid=True)
    # Run A: entry Jun 1 @100×10, closed Jun 5 @110 ⇒ its own P&L is +100.
    _write_round_trip(config, date_iso="2026-06-01",
                      entry_at="2026-06-01T18:00:00Z", entry_price=100.0, entry_qty=10.0,
                      close_date="2026-06-05", close_at="2026-06-05T20:30:00Z",
                      close_price=110.0, close_qty=10.0)
    # Run B: re-entry Jun 10 @120×5, closed Jun 11 @115 ⇒ its own P&L is −25.
    _write_round_trip(config, date_iso="2026-06-10",
                      entry_at="2026-06-10T18:00:00Z", entry_price=120.0, entry_qty=5.0,
                      close_date="2026-06-11", close_at="2026-06-11T20:30:00Z",
                      close_price=115.0, close_qty=5.0)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher, now=datetime(2026, 6, 20, 0, 0, tzinfo=timezone.utc))
    by_run = {record.run_id: record for record in read_outcomes(config)}
    a = by_run["2026-06-01-us-NVDA-brief-1"]
    assert a.paper.realized_pnl == pytest.approx((110.0 - 100.0) * 10.0)
    assert a.paper.closed is True
    b = by_run["2026-06-10-us-NVDA-brief-1"]
    assert b.paper.realized_pnl == pytest.approx((115.0 - 120.0) * 5.0)
    assert b.paper.closed is True


@pytest.mark.unit
def test_paper_not_duplicated_onto_the_closing_sell_run(tmp_path):
    """The SELL run that submitted the close executed live, but the position's
    P&L belongs to the entry-owning BUY run alone — attributing it twice would
    double-count the position in the per-arm paper totals."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_decision(config, date_iso="2026-06-05", decided_at="2026-06-05T12:00:00Z",
                   decision="SELL", plan=SELL_PLAN, plan_valid=True)
    _write_round_trip(config, date_iso="2026-06-01",
                      entry_at="2026-06-01T18:00:00Z", entry_price=100.0, entry_qty=10.0,
                      close_date="2026-06-05", close_at="2026-06-05T20:30:00Z",
                      close_price=110.0, close_qty=10.0)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    by_run = {record.run_id: record for record in read_outcomes(config)}
    buy = by_run["2026-06-01-us-NVDA-brief-1"]
    assert buy.paper.realized_pnl == pytest.approx(100.0)
    sell = by_run["2026-06-05-us-NVDA-brief-1"]
    assert sell.paper is None  # its own date's entry never filled


def _write_entry(config, *, date_iso, entry_at, entry_price, entry_qty):
    entry_cid = f"{date_iso}-us-NVDA-entry"
    run_id = f"{date_iso}-us-NVDA-brief-1"
    write_order(config, run_id=run_id, client_order_id=entry_cid,
                written_at=f"{date_iso}T14:00:00Z", broker_status="accepted")
    write_order(config, run_id=run_id, client_order_id=entry_cid, kind="refresh", order_kind=None,
                written_at=entry_at, broker_status="filled", filled_avg_price=entry_price,
                filled_qty=entry_qty)
    return entry_cid, run_id


def _write_leg(config, entry_cid, run_id, leg, *, written_at, status, price=None, qty=0.0):
    write_order(config, run_id=run_id, client_order_id=f"{entry_cid}-{leg}", kind="refresh",
                order_kind=None, written_at=written_at, broker_status=status,
                limit_price=None if leg == "stop" else 110.0, stop_price=90.0 if leg == "stop" else None,
                target_price=None, filled_avg_price=price, filled_qty=qty)


@pytest.mark.unit
def test_paper_realizes_a_bracket_target_exit(tmp_path):
    """The broker's own take-profit leg closed the position: no close row
    exists, and the leg's fill alone realizes the run's P&L and closes it."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    cid, run_id = _write_entry(config, date_iso="2026-06-01", entry_at="2026-06-01T18:00:00Z",
                               entry_price=100.0, entry_qty=10.0)
    _write_leg(config, cid, run_id, "target", written_at="2026-06-03T13:00:00Z", status="filled",
               price=110.2, qty=10.0)
    _write_leg(config, cid, run_id, "stop", written_at="2026-06-03T13:00:00Z", status="canceled")
    run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}))
    (record,) = read_outcomes(config)
    assert record.paper.realized_pnl == pytest.approx((110.2 - 100.0) * 10.0)
    assert record.paper.closed is True


@pytest.mark.unit
def test_paper_adds_a_partial_stop_fill_to_a_close(tmp_path):
    """A stop leg partly filled before a SELL close canceled it: both fills
    exit the position, never more than its filled quantity."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    _write_round_trip(config, date_iso="2026-06-01",
                      entry_at="2026-06-01T18:00:00Z", entry_price=100.0, entry_qty=10.0,
                      close_date="2026-06-05", close_at="2026-06-05T20:30:00Z",
                      close_price=95.0, close_qty=6.0)
    cid, run_id = "2026-06-01-us-NVDA-entry", "2026-06-01-us-NVDA-brief-1"
    _write_leg(config, cid, run_id, "stop", written_at="2026-06-05T15:30:00Z", status="canceled",
               price=90.0, qty=4.0)
    _write_leg(config, cid, run_id, "target", written_at="2026-06-05T15:30:00Z", status="canceled")
    run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}))
    (record,) = read_outcomes(config)
    assert record.paper.realized_pnl == pytest.approx((90.0 - 100.0) * 4.0 + (95.0 - 100.0) * 6.0)
    assert record.paper.closed is True


@pytest.mark.unit
def test_paper_ties_each_leg_to_its_own_entry(tmp_path):
    """Legs are tied to their entry by id, not by time: run A's stop leg
    recorded after run B's entry still exits A, and B's target exits B only."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_decision(config, date_iso="2026-06-10", decided_at="2026-06-10T12:00:00Z",
                   decision="BUY", plan=BUY_PLAN, plan_valid=True)
    a_cid, a_run = _write_entry(config, date_iso="2026-06-01", entry_at="2026-06-01T18:00:00Z",
                                entry_price=100.0, entry_qty=10.0)
    b_cid, b_run = _write_entry(config, date_iso="2026-06-10", entry_at="2026-06-10T18:00:00Z",
                                entry_price=120.0, entry_qty=5.0)
    _write_leg(config, a_cid, a_run, "stop", written_at="2026-06-11T13:00:00Z", status="filled",
               price=90.0, qty=10.0)  # first recorded after B's entry (a refresh backfill)
    _write_leg(config, b_cid, b_run, "target", written_at="2026-06-12T13:00:00Z", status="filled",
               price=130.0, qty=5.0)
    run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}), now=datetime(2026, 6, 20, tzinfo=timezone.utc))
    by_run = {record.run_id: record for record in read_outcomes(config)}
    assert by_run[a_run].paper.realized_pnl == pytest.approx((90.0 - 100.0) * 10.0)
    assert by_run[a_run].paper.closed is True
    assert by_run[b_run].paper.realized_pnl == pytest.approx((130.0 - 120.0) * 5.0)
    assert by_run[b_run].paper.closed is True


@pytest.mark.unit
def test_paper_never_mixes_units_when_the_legs_outsell_the_entry(tmp_path):
    """Review round 1 F4: an 8:1 split while held — the leg sold 80 shares at
    a post-split price against 10 bought; no P&L is frozen from mixed units."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    cid, run_id = _write_entry(config, date_iso="2026-06-01", entry_at="2026-06-01T18:00:00Z",
                               entry_price=100.0, entry_qty=10.0)
    _write_leg(config, cid, run_id, "target", written_at="2026-06-03T13:00:00Z", status="filled",
               price=13.75, qty=80.0)
    run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}))
    (record,) = read_outcomes(config)
    assert record.paper is None


@pytest.mark.unit
def test_paper_stays_null_while_the_legs_are_open(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    cid, run_id = _write_entry(config, date_iso="2026-06-01", entry_at="2026-06-01T18:00:00Z",
                               entry_price=100.0, entry_qty=10.0)
    _write_leg(config, cid, run_id, "target", written_at="2026-06-02T13:00:00Z", status="new")
    _write_leg(config, cid, run_id, "stop", written_at="2026-06-02T13:00:00Z", status="held")
    run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}))
    (record,) = read_outcomes(config)
    assert record.paper is None


@pytest.mark.unit
def test_paper_close_window_is_bounded_by_the_next_entry(tmp_path):
    """Closes at/after the ticker's NEXT filled entry belong to that later
    position: run A's partially-closed position must not absorb run B's close."""
    config = make_config(tmp_path)
    write_decision(config, decision="BUY", plan=BUY_PLAN, plan_valid=True)
    write_decision(config, date_iso="2026-06-10", decided_at="2026-06-10T12:00:00Z",
                   decision="BUY", plan=BUY_PLAN, plan_valid=True)
    # Run A: entry @100×10, expired DAY close carries a 4-share partial fill.
    _write_round_trip(config, date_iso="2026-06-01",
                      entry_at="2026-06-01T18:00:00Z", entry_price=100.0, entry_qty=10.0,
                      close_date="2026-06-05", close_at="2026-06-05T20:30:00Z",
                      close_price=110.0, close_qty=4.0, close_status="expired")
    # Run B: re-entry @120×5, fully closed @115 — 5 shares run A must NOT take.
    _write_round_trip(config, date_iso="2026-06-10",
                      entry_at="2026-06-10T18:00:00Z", entry_price=120.0, entry_qty=5.0,
                      close_date="2026-06-11", close_at="2026-06-11T20:30:00Z",
                      close_price=115.0, close_qty=5.0)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher, now=datetime(2026, 6, 20, 0, 0, tzinfo=timezone.utc))
    by_run = {record.run_id: record for record in read_outcomes(config)}
    a = by_run["2026-06-01-us-NVDA-brief-1"]
    assert a.paper.realized_pnl == pytest.approx((110.0 - 100.0) * 4.0)
    assert a.paper.closed is False  # 6 shares still open — B's close excluded
    b = by_run["2026-06-10-us-NVDA-brief-1"]
    assert b.paper.realized_pnl == pytest.approx((115.0 - 120.0) * 5.0)
    assert b.paper.closed is True


# ---------------------------------------------------------------------------
# Row selection: ERROR rows, session disjointness
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_error_rows_are_skipped(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, decision="ERROR", plan=None, plan_valid=False)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    summary, _ = run(config, fetcher)
    assert (summary["settled"], summary["skipped"]) == (0, 1)
    assert read_outcomes(config) == []


@pytest.mark.unit
def test_sessions_settle_disjoint_rows(tmp_path):
    config = make_config(tmp_path)
    write_decision(config)  # us NVDA
    write_decision(config, ticker="600519.SS", session="cn", decided_at="2026-06-01T01:00:00Z")
    fetcher = FakeBars(
        {
            "NVDA": NVDA_BARS,
            "SPY": SPY_BARS,
            "600519.SS": weekday_bars(JUN1, [1400.0, 1414.0]),
            "000001.SS": weekday_bars(JUN1, [3000.0, 3060.0]),
        }
    )
    summary, _ = run(config, fetcher, session="us")
    assert summary["settled"] == 1
    assert [r.run_id for r in read_outcomes(config)] == ["2026-06-01-us-NVDA-brief-1"]
    summary, _ = run(config, fetcher, session="cn")
    assert summary["settled"] == 1
    assert {r.run_id for r in read_outcomes(config)} == {
        "2026-06-01-us-NVDA-brief-1",
        "2026-06-01-cn-600519.SS-brief-1",
    }


# ---------------------------------------------------------------------------
# Adapter refresh: sole subprocess, warn degrade
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_refresh_invokes_the_adapter_cli_and_nothing_else(tmp_path):
    config = make_config(tmp_path)
    write_decision(config)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    _, refresh = run(config, fetcher)
    # Settle NEVER constructs a broker client: its one and only subprocess is
    # the adapter's refresh entrypoint (the sole broker gateway).
    assert len(refresh.calls) == 1
    argv, timeout = refresh.calls[0]
    assert argv == [
        str(config.python_executable), "-m", "pipeline.execution_adapter", "refresh",
    ]
    assert timeout == settle.REFRESH_TIMEOUT_S


@pytest.mark.unit
def test_refresh_failure_degrades_to_warn_and_outcomes_still_compute(tmp_path):
    # Adapter absent / spawn failure.
    config = make_config(tmp_path / "absent")
    write_decision(config)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    summary, _ = run(config, fetcher, refresh=FakeRefresh(exc=OSError("no interpreter")))
    assert summary["refresh_ok"] is False
    assert "could not run" in summary["refresh_error"]
    assert summary["settled"] == 1  # outcomes computation proceeded
    assert len(read_outcomes(config)) == 1

    # Adapter present but failing (e.g. keys not configured) — stderr one-liner
    # surfaces in the reason.
    config = make_config(tmp_path / "failing")
    write_decision(config)
    summary, _ = run(
        config,
        FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}),
        refresh=FakeRefresh(
            returncode=1,
            stderr="execution-adapter: ALPACA_API_KEY / ALPACA_SECRET_KEY not configured in .env\n",
        ),
    )
    assert summary["refresh_ok"] is False
    assert "exited 1" in summary["refresh_error"]
    assert "ALPACA_API_KEY" in summary["refresh_error"]
    assert summary["settled"] == 1


@pytest.mark.unit
@pytest.mark.parametrize(("stdout", "ok", "reason"), [
    ('INFO noise\n{"entrypoint": "refresh", "errors": 0}\n', True, None),
    ('{"entrypoint": "refresh", "refreshed": 3, "errors": 2}\n', False, "adapter refresh reported 2 errors"),
    ('{"entrypoint": "refresh", "errors": 1}\n', False, "adapter refresh reported 1 error"),
    ("", False, "adapter refresh exited 0 without a summary error count"),
    ("not json\n", False, "adapter refresh exited 0 without a summary error count"),
    ('{"entrypoint": "refresh"}\n', False, "adapter refresh exited 0 without a summary error count"),
    ('{"entrypoint": "refresh", "errors": true}\n', False, "adapter refresh exited 0 without a summary error count"),
])
def test_a_refresh_that_counted_errors_degrades_settle_to_warn(tmp_path, stdout, ok, reason):
    """Orchestrator "Settle step (0)": a failed leg read or an entry the
    broker cannot return is counted in the refresh summary's ``errors``, not
    in its exit code — an exit 0 is a success only with ``errors: 0``. The
    outcomes still compute either way."""
    config = make_config(tmp_path)
    write_decision(config)
    summary, _ = run(config, FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS}), refresh=FakeRefresh(stdout=stdout))
    assert (summary["refresh_ok"], summary["refresh_error"]) == (ok, reason)
    assert summary["settled"] == 1


# ---------------------------------------------------------------------------
# Settle log + CLI
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_settle_log_gets_one_line_per_settled_run(tmp_path):
    config = make_config(tmp_path)
    write_decision(config)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    run(config, fetcher)
    log_path = config.ledger_dir / "settle.log"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "2026-06-01-us-NVDA-brief-1" in lines[0]
    assert "settled" in lines[0]
    # An idempotent re-run settles nothing and logs nothing.
    run(config, fetcher)
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.unit
def test_run_settle_rejects_unknown_session(tmp_path):
    config = make_config(tmp_path)
    with pytest.raises(ValueError, match="unknown session"):
        settle.run_settle(
            config=config,
            session="uk",
            bars_fetcher=FakeBars({}),
            refresh_runner=FakeRefresh(),
            clock=lambda: NOW_LATE,
        )


@pytest.mark.unit
def test_cli_main_prints_the_summary_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    config = make_config(tmp_path)
    write_decision(config)
    fetcher = FakeBars({"NVDA": NVDA_BARS, "SPY": SPY_BARS})
    exit_code = settle.main(
        ["--session", "us", "--date", "2026-06-01"],
        bars_fetcher=fetcher,
        refresh_runner=FakeRefresh(),
        clock=lambda: NOW_LATE,
    )
    assert exit_code == 0
    out_lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    summary = json.loads(out_lines[-1])
    assert summary["entrypoint"] == "settle"
    assert summary["date"] == "2026-06-01"
    assert summary["session"] == "us"
    assert summary["settled"] == 1
    assert summary["refresh_ok"] is True
    assert (config.ledger_dir / "outcomes.jsonl").exists()

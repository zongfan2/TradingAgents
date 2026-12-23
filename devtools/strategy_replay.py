"""Research-only comparison of entry filters on recorded US BUY plans.

specs/daily-review.md R4: reads the ledger and the ticker briefs, makes no
network call and writes nothing; no trading rule reads its output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path

from pydantic import ValidationError

from pipeline.config import PipelineConfig, load_config
from pipeline.contracts.ledger import DecisionRecord, ExecutionReplay
from pipeline.daily_review import return_stats
from pipeline.execution_adapter import _attempt_number, brief_impact_reason, non_candidate_reason
from webui.aggregates import latest_outcomes, parse_jsonl, select_latest_complete_pairs

VARIANTS = {
    "all": lambda t: True,
    "s8c_non_mixed": lambda t: t["brief"] == "non-mixed",
    "s8c_non_mixed_1r": lambda t: t["brief"] == "non-mixed" and t["planned_r"] >= 1 - 1e-9,
    "no_brief_reference": lambda t: t["brief"] == "absent",
}


def scheduled_buys(decision_rows: Sequence[Mapping]) -> tuple[list[DecisionRecord], int]:
    """The executable BUY plans among the latest scheduled US brief attempts
    per (date, ticker), and how many rows the contract could not read."""
    latest: dict[tuple[date, str], DecisionRecord] = {}
    unparseable = 0
    for row in select_latest_complete_pairs(decision_rows)[1]:
        if row.get("session") != "us" or row.get("arm") != "brief" or row.get("trigger") == "manual":
            continue
        try:
            record = DecisionRecord.parse_lenient(row)
        except ValidationError:
            unparseable += 1
            continue
        key = (record.date, record.ticker)
        if key not in latest or _attempt_number(record.run_id) >= _attempt_number(latest[key].run_id):
            latest[key] = record
    buys = [r for r in latest.values() if r.decision == "BUY" and non_candidate_reason(r) is None]
    return sorted(buys, key=lambda r: (r.date, r.ticker)), unparseable


def replay_return(record: DecisionRecord, outcome: Mapping | None) -> tuple[str, float | None]:
    """``(state, gross return in %)``; only a ``closed`` replay has a return."""
    raw = (outcome or {}).get("execution_replay")
    if raw is None:
        return "no-replay", None
    try:
        replay = ExecutionReplay.parse_lenient(raw)
    except (ValidationError, TypeError):
        return "unusable", None
    if replay.session_closed:
        return "session-closed", None
    if replay.session_unread:
        return "session-unread", None
    if not replay.entry_filled:
        return "unfilled", None
    if replay.ambiguous:
        return "ambiguous", None
    if replay.realized_rr is None:
        return "open", None
    risk = record.plan.entry_zone[1] - record.plan.stop
    if not all(map(math.isfinite, (replay.realized_rr, replay.fill_price, risk))) or replay.fill_price <= 0 or risk <= 0:
        return "unusable", None
    return "closed", 100 * replay.realized_rr * risk / replay.fill_price


def brief_state(record: DecisionRecord, config: PipelineConfig) -> str:
    """The adapter's S8c verdict on the brief the run read: ``non-mixed``,
    ``mixed``, ``unverified`` (missing, changed, or outside the brief
    directory), or ``absent`` when the run read none."""
    ref = record.inputs.ticker_brief
    if ref is None:
        return "absent"
    try:
        base = Path(config.ticker_brief_dir).resolve()
        if base not in (base / ref.path).resolve().parents:
            return "unverified"
        reason = brief_impact_reason(record, config)
    except (OSError, ValueError):
        return "unverified"
    return {None: "non-mixed", "mixed-brief": "mixed"}.get(reason, "unverified")


def _stamped_by(value: object, until: date) -> bool:
    """Whether a ledger timestamp falls on or before the UTC day ``until``;
    a missing, malformed or naive one does not."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return moment.tzinfo is not None and moment.astimezone(timezone.utc).date() <= until
    except (ValueError, OverflowError):
        return False


def compare(decision_rows: Sequence[Mapping], outcome_rows: Sequence[Mapping], config: PipelineConfig, *,
            until: date | None = None, split: date | None = None, cost_bps: float = 0.0) -> dict:
    """The whole report (specs/daily-review.md R4)."""
    if until is not None:  # before any selection: a later rerun of an old slot must not replace its attempt
        decision_rows = [r for r in decision_rows if str(r.get("date") or "9")[:10] <= until.isoformat()
                         and _stamped_by(r.get("decided_at"), until)]
        outcome_rows = [r for r in outcome_rows if _stamped_by(r.get("settled_at"), until)]
    outcomes = latest_outcomes(outcome_rows)
    records, unparseable = scheduled_buys(decision_rows)
    states: Counter[str] = Counter()
    trades = []
    for record in records:
        state, gross = replay_return(record, outcomes.get(record.run_id))
        states[state] += 1
        if gross is None:
            continue
        limit, stop = record.plan.entry_zone[1], record.plan.stop
        trades.append({
            "date": record.date, "return": gross - cost_bps / 100, "brief": brief_state(record, config),
            "planned_r": (record.plan.targets[0] - limit) / (limit - stop),
            "eval_missing": "missing" in (record.macro_eval_verdict, record.ticker_eval_verdict)})
    if split is None and trades:
        split = trades[len(trades) // 2]["date"]  # records are in date order
    periods = {"whole": lambda t: True, "before_split": lambda t: t["date"] < split,
               "from_split": lambda t: t["date"] >= split}
    scopes = {"any_eval": trades, "without_missing_eval": [t for t in trades if not t["eval_missing"]]}
    return {
        "until": until and until.isoformat(), "split": split and split.isoformat(), "cost_bps": cost_bps,
        "plans": len(records), "unparseable": unparseable, "states": dict(sorted(states.items())),
        "closed_by_brief": dict(sorted(Counter(t["brief"] for t in trades).items())),
        "closed_with_missing_eval": sum(t["eval_missing"] for t in trades),
        "results": {scope: {name: {period: return_stats([t["return"] for t in rows if keep(t) and within(t)])
                                   for period, within in periods.items()}
                            for name, keep in VARIANTS.items()}
                    for scope, rows in scopes.items()},
    }


def render(report: Mapping) -> str:
    lines = [f"{key}: {value}" for key, value in report.items() if key != "results"]
    lines += ["", f"{'eval scope':<21} {'variant':<19} {'period':<13} {'n':>4} {'win %':>6} {'avg win %':>9} {'avg %':>7}"]
    for scope, variants in report["results"].items():
        for variant, periods in variants.items():
            for period, s in periods.items():
                rate, win, mean = ("-" if s[k] is None else s[k] for k in
                                   ("win_rate_pct", "mean_win_pct", "mean_return_pct"))
                lines.append(f"{scope:<21} {variant:<19} {period:<13} {s['n']:>4} {rate:>6} {win:>9} {mean:>7}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m devtools.strategy_replay", description=__doc__.splitlines()[0])
    parser.add_argument("--ledger-dir", help="default: the pipeline's ledger directory")
    parser.add_argument("--ticker-brief-dir", help="default: the pipeline's ticker brief directory")
    parser.add_argument("--until", type=date.fromisoformat, help="ignore rows decided or settled after this UTC day")
    parser.add_argument("--split", type=date.fromisoformat, help="first date of the later period")
    parser.add_argument("--cost-bps", type=float, default=0.0, help="round-trip cost per trade, in basis points")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    if not (math.isfinite(args.cost_bps) and args.cost_bps >= 0):
        parser.error("--cost-bps must be a finite number >= 0")
    env = dict(os.environ)
    if args.ledger_dir:
        env["TRADINGAGENTS_LEDGER_DIR"] = args.ledger_dir
    if args.ticker_brief_dir:
        env["TRADINGAGENTS_TICKER_BRIEF_DIR"] = args.ticker_brief_dir
    config = load_config(env)
    try:
        raw = {name: (config.ledger_dir / f"{name}.jsonl").read_bytes() for name in ("decisions", "outcomes")}
    except OSError as exc:
        print(f"error: ledger unreadable: {exc}", file=sys.stderr)
        return 1
    rows = {name: parse_jsonl(data.decode("utf-8", errors="replace")) for name, data in raw.items()}
    report = {"sha256": {name: hashlib.sha256(data).hexdigest() for name, data in raw.items()},
              **compare(rows["decisions"], rows["outcomes"], config, until=args.until, split=args.split,
                        cost_bps=args.cost_bps)}
    print(json.dumps(report, indent=1) if args.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())

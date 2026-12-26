"""webui/aggregates.py: A/B aggregates against hand-computed fixture ledgers (R2).

Every expected number below is derived by hand from THE FIXTURE at the top of
this file; the arithmetic is spelled out in comments next to each assertion so
a failure can be re-checked without re-deriving the contract. Covers the
ledger contract's aggregate definitions: latest-complete-attempt pair
selection (and its dedup pair counting), direction agreement, hit rates and
excess returns at d1/d5/d20 with SELL negation and HOLD exclusion, plan
quality with ambiguous-replay exclusion, eval weighting (consumed-fail rows
out; feeds rows never excluded by verdicts they did not consume), the
paired-only restriction, per-preset filtering, per-ticker clustering /
per-date stratification, latest-outcome selection, and the derived
submitted-vs-filled execution states.
"""

import pytest

from webui import aggregates as ag

# ---------------------------------------------------------------------------
# Fixture ledger
# ---------------------------------------------------------------------------


def _decision(
    run_id,
    *,
    date,
    ticker,
    arm,
    decision,
    pair_id=None,
    session="us",
    preset="p1",
    trigger="core",
    macro_verdict="pass",
    ticker_verdict="pass",
    consumed_macro=True,
    consumed_ticker=True,
    plan_valid=False,
):
    ref = {"path": "x", "generated_at": "2026-08-03T12:00:00Z", "sha256": "aa"}
    return {
        "run_id": run_id,
        "pair_id": pair_id,
        "date": date,
        "session": session,
        "ticker": ticker,
        "arm": arm,
        "preset": preset,
        "trigger": trigger,
        "macro_eval_verdict": macro_verdict,
        "ticker_eval_verdict": ticker_verdict,
        "inputs": {
            "macro_brief": ref if consumed_macro else None,
            "ticker_brief": ref if consumed_ticker else None,
            "pool": ref,
            "config_digest": "d",
        },
        "decided_at": f"{date}T13:00:00Z",
        "decision": decision,
        "plan_valid": plan_valid,
    }


# NVDA pairing attempt a1 is superseded by a2 (both arms present in both);
# TSLA's only attempt never completed (brief arm alone) — excluded everywhere;
# MSFT is an unpaired manual HOLD; r9 is an unpaired 08-04 SELL on preset p2.
DECISIONS = [
    # r1/r2 — superseded attempt a1; r1 carries a poison outcome (+0.50 d1)
    # so any wrong inclusion breaks the means below.
    _decision(
        "2026-08-03-us-NVDA-brief-1", date="2026-08-03", ticker="NVDA", arm="brief",
        decision="BUY", pair_id="2026-08-03-us-NVDA-a1", plan_valid=True,
    ),
    _decision(
        "2026-08-03-us-NVDA-feeds-1", date="2026-08-03", ticker="NVDA", arm="feeds",
        decision="SELL", pair_id="2026-08-03-us-NVDA-a1",
        consumed_macro=False, consumed_ticker=False,
    ),
    # r3 — selected NVDA brief row: BUY, clean evals, valid plan, filled order.
    _decision(
        "2026-08-03-us-NVDA-brief-2", date="2026-08-03", ticker="NVDA", arm="brief",
        decision="BUY", pair_id="2026-08-03-us-NVDA-a2", plan_valid=True,
    ),
    # r4 — selected NVDA feeds row: fail verdicts RECORDED but briefs not
    # consumed (inputs null) ⇒ never excluded by eval weighting.
    _decision(
        "2026-08-03-us-NVDA-feeds-2", date="2026-08-03", ticker="NVDA", arm="feeds",
        decision="BUY", pair_id="2026-08-03-us-NVDA-a2", plan_valid=True,
        macro_verdict="fail", ticker_verdict="fail",
        consumed_macro=False, consumed_ticker=False,
    ),
    # r5 — AMD brief: consumed ticker brief with a fail verdict ⇒ excluded in
    # the excluding_fail weighting (and its pair with it).
    _decision(
        "2026-08-03-us-AMD-brief-1", date="2026-08-03", ticker="AMD", arm="brief",
        decision="BUY", pair_id="2026-08-03-us-AMD-a1", plan_valid=True,
        ticker_verdict="fail",
    ),
    # r6 — AMD feeds: SELL (disagreement with r5's BUY).
    _decision(
        "2026-08-03-us-AMD-feeds-1", date="2026-08-03", ticker="AMD", arm="feeds",
        decision="SELL", pair_id="2026-08-03-us-AMD-a1",
        consumed_macro=False, consumed_ticker=False,
    ),
    # r7 — TSLA: paired row whose attempt never completed ⇒ excluded
    # everywhere (poison outcome +0.99 d1 guards the exclusion).
    _decision(
        "2026-08-03-us-TSLA-brief-1", date="2026-08-03", ticker="TSLA", arm="brief",
        decision="BUY", pair_id="2026-08-03-us-TSLA-a1", plan_valid=True,
    ),
    # r8 — unpaired manual HOLD: in row counts, out of every return metric.
    _decision(
        "2026-08-03-us-MSFT-brief-1", date="2026-08-03", ticker="MSFT", arm="brief",
        decision="HOLD", trigger="manual",
    ),
    # r9 — unpaired 08-04 SELL, preset p2 (preset filter + date stratum).
    _decision(
        "2026-08-04-us-NVDA-feeds-1", date="2026-08-04", ticker="NVDA", arm="feeds",
        decision="SELL", preset="p2",
        consumed_macro=False, consumed_ticker=False,
    ),
]


def _outcome(run_id, settled_at, returns, bench, replay=None, paper=None):
    return {
        "run_id": run_id,
        "settled_at": settled_at,
        "returns": returns,
        "benchmark_returns": bench,
        "plan_replay": replay,
        "paper": paper,
    }


OUTCOMES = [
    # r3: an older settled row (d1 −0.05 → would be a miss) is superseded by
    # the 08-10 row — latest-settled_at selection is what makes d1 a hit.
    _outcome(
        "2026-08-03-us-NVDA-brief-2", "2026-08-04T12:00:00Z",
        {"d1": -0.05, "d5": None, "d20": None}, {"d1": 0.0, "d5": None, "d20": None},
    ),
    _outcome(
        "2026-08-03-us-NVDA-brief-2", "2026-08-10T12:00:00Z",
        {"d1": 0.02, "d5": 0.05, "d20": None}, {"d1": 0.01, "d5": 0.01, "d20": None},
        replay={
            "entry_hit": True, "stop_hit_first": False, "target_hit_first": True,
            "ambiguous": False, "realized_rr": 1.5,
        },
        paper={"realized_pnl": 100.0, "closed": True},
    ),
    # r4: BUY miss; ambiguous replay (both levels in one bar) — excluded from
    # R:R and target-first, still counted for entry-hit.
    _outcome(
        "2026-08-03-us-NVDA-feeds-2", "2026-08-10T12:00:00Z",
        {"d1": 0.00, "d5": None, "d20": None}, {"d1": 0.01, "d5": None, "d20": None},
        replay={
            "entry_hit": True, "stop_hit_first": True, "target_hit_first": True,
            "ambiguous": True, "realized_rr": None,
        },
    ),
    # r5: BUY hit; replay never entered.
    _outcome(
        "2026-08-03-us-AMD-brief-1", "2026-08-10T12:00:00Z",
        {"d1": 0.03, "d5": None, "d20": None}, {"d1": 0.01, "d5": None, "d20": None},
        replay={
            "entry_hit": False, "stop_hit_first": False, "target_hit_first": False,
            "ambiguous": False, "realized_rr": None,
        },
    ),
    # r6: SELL hit (−0.02 < 0.01); excess = b − r = 0.03.
    _outcome(
        "2026-08-03-us-AMD-feeds-1", "2026-08-10T12:00:00Z",
        {"d1": -0.02, "d5": None, "d20": None}, {"d1": 0.01, "d5": None, "d20": None},
    ),
    # Poison outcomes for rows that MUST be excluded by pair selection.
    _outcome(
        "2026-08-03-us-NVDA-brief-1", "2026-08-10T12:00:00Z",
        {"d1": 0.50, "d5": 0.50, "d20": 0.50}, {"d1": 0.0, "d5": 0.0, "d20": 0.0},
    ),
    _outcome(
        "2026-08-03-us-TSLA-brief-1", "2026-08-10T12:00:00Z",
        {"d1": 0.99, "d5": None, "d20": None}, {"d1": 0.0, "d5": None, "d20": None},
    ),
    # r8 HOLD: excluded from hit/excess despite having returns.
    _outcome(
        "2026-08-03-us-MSFT-brief-1", "2026-08-10T12:00:00Z",
        {"d1": 0.10, "d5": None, "d20": None}, {"d1": 0.0, "d5": None, "d20": None},
    ),
    # r9: SELL miss (0.02 > 0.01); excess = 0.01 − 0.02 = −0.01.
    _outcome(
        "2026-08-04-us-NVDA-feeds-1", "2026-08-10T12:00:00Z",
        {"d1": 0.02, "d5": None, "d20": None}, {"d1": 0.01, "d5": None, "d20": None},
    ),
]


def _order(run_id, kind, written_at, *, cid, dry_run=False, status=None, reason=None, **extra):
    return {
        "run_id": run_id,
        "written_at": written_at,
        "session": "us",
        "ticker": run_id.split("-")[4],
        "kind": kind,
        "dry_run": dry_run,
        "reason": reason,
        "client_order_id": cid,
        "broker_status": status,
        **extra,
    }


ORDERS = [
    # r3: live submit + later fill refresh ⇒ derived state "filled".
    _order("2026-08-03-us-NVDA-brief-2", "intent", "2026-08-03T13:04:00Z",
           cid="2026-08-03-us-NVDA-entry"),
    _order("2026-08-03-us-NVDA-brief-2", "submitted", "2026-08-03T13:05:00Z",
           cid="2026-08-03-us-NVDA-entry"),
    _order("2026-08-03-us-NVDA-brief-2", "refresh", "2026-08-03T14:00:00Z",
           cid="2026-08-03-us-NVDA-entry", status="filled",
           filled_avg_price=283.6, filled_qty=12),
    # r5: live submit; the ONLY "filled" refresh is EARLIER than the submit
    # (must not count — the join rule requires a LATER refresh row) and the
    # later refresh is merely accepted ⇒ derived state stays "submitted".
    _order("2026-08-03-us-AMD-brief-1", "submitted", "2026-08-03T13:06:00Z",
           cid="2026-08-03-us-AMD-entry"),
    _order("2026-08-03-us-AMD-brief-1", "refresh", "2026-08-03T13:00:00Z",
           cid="2026-08-03-us-AMD-entry", status="filled"),
    _order("2026-08-03-us-AMD-brief-1", "refresh", "2026-08-03T14:00:00Z",
           cid="2026-08-03-us-AMD-entry", status="accepted"),
    # r4: dry-run submission (never reached the broker).
    _order("2026-08-03-us-NVDA-feeds-2", "submitted", "2026-08-03T13:05:30Z",
           cid="2026-08-03-us-NVDA-entry", dry_run=True),
    # r6: skipped with a reason.
    _order("2026-08-03-us-AMD-feeds-1", "skip", "2026-08-03T13:05:40Z",
           cid="2026-08-03-us-AMD-entry", dry_run=True, reason="EXECUTION_HALT active"),
]


def _agg(**kwargs):
    return ag.compute_ab_aggregates(DECISIONS, ORDERS, OUTCOMES, **kwargs)


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_latest_outcome_selection_uses_greatest_settled_at():
    latest = ag.latest_outcomes(OUTCOMES)
    # r3 has two rows; the 08-10 one (d1 = +0.02) supersedes the 08-04 one.
    assert latest["2026-08-03-us-NVDA-brief-2"]["returns"]["d1"] == 0.02


@pytest.mark.unit
def test_derived_execution_states_submitted_vs_filled():
    states = ag.derive_execution_states(ORDERS)
    # r3: submitted 13:05 + refresh 14:00 broker_status=filled ⇒ filled.
    assert states["2026-08-03-us-NVDA-brief-2"]["state"] == "filled"
    assert states["2026-08-03-us-NVDA-brief-2"]["filled_avg_price"] == 283.6
    # r5: the filled refresh predates the submit; the later one is only
    # accepted ⇒ submitted, NOT filled (contract: "plus a later refresh row").
    assert states["2026-08-03-us-AMD-brief-1"]["state"] == "submitted"
    # r4: dry-run submit never reached the broker.
    assert states["2026-08-03-us-NVDA-feeds-2"]["state"] == "dry_run"
    # r6: skip row with its reason surfaced.
    assert states["2026-08-03-us-AMD-feeds-1"]["state"] == "skipped"
    assert states["2026-08-03-us-AMD-feeds-1"]["skip_reasons"] == ["EXECUTION_HALT active"]
    # r8 wrote no order rows at all.
    assert "2026-08-03-us-MSFT-brief-1" not in states


@pytest.mark.unit
def test_derived_execution_details_ignore_bracket_leg_rows():
    """Leg rows carry the entry's run_id but describe its exit: the run's
    fill details stay the entry's own."""
    leg = _order("2026-08-03-us-NVDA-brief-2", "refresh", "2026-08-05T15:00:00Z",
                 cid="2026-08-03-us-NVDA-entry-target")
    leg.update(order_kind=None, broker_status="filled", filled_avg_price=301.0, filled_qty=12)
    states = ag.derive_execution_states([*ORDERS, leg])
    assert states["2026-08-03-us-NVDA-brief-2"]["state"] == "filled"
    assert states["2026-08-03-us-NVDA-brief-2"]["filled_avg_price"] == 283.6


@pytest.mark.unit
def test_bracket_leg_pattern_matches_the_contract_and_the_module_stays_pipeline_free():
    """The leg-id pattern is kept local (this module is stdlib-only); it must
    match the contract module's, and importing it loads no pipeline module."""
    import subprocess
    import sys

    from pipeline.contracts.ledger import BRACKET_LEG_CID_RE

    assert ag.BRACKET_LEG_CID_RE.pattern == BRACKET_LEG_CID_RE.pattern
    probe = "import sys, webui.aggregates; print(sorted(m for m in sys.modules if m.split('.')[0] == 'pipeline'))"
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


@pytest.mark.unit
def test_pair_selection_latest_complete_attempt_and_dedup():
    pairs, kept = ag.select_latest_complete_pairs(DECISIONS)
    # NVDA has attempts a1 and a2 (both complete) ⇒ a2 selected; AMD has a1;
    # TSLA's attempt never completed ⇒ no pair. Dedup count: 2 pairs, not 3
    # attempts and not 4 paired-row couples.
    assert [(p["key"][2], p["attempt"]) for p in pairs] == [("AMD", 1), ("NVDA", 2)]
    kept_ids = {row["run_id"] for row in kept}
    # kept = both rows of each selected pair + the unpaired rows (r8, r9);
    # a1 rows (r1, r2) and the incomplete TSLA row (r7) are excluded everywhere.
    assert kept_ids == {
        "2026-08-03-us-NVDA-brief-2", "2026-08-03-us-NVDA-feeds-2",
        "2026-08-03-us-AMD-brief-1", "2026-08-03-us-AMD-feeds-1",
        "2026-08-03-us-MSFT-brief-1", "2026-08-04-us-NVDA-feeds-1",
    }


@pytest.mark.unit
def test_consumed_eval_failed_requires_consumption():
    # r5 consumed a ticker brief whose verdict is fail ⇒ excluded.
    assert ag.consumed_eval_failed(DECISIONS[4]) is True
    # r4 records fail verdicts but consumed neither brief (inputs null) ⇒ kept.
    assert ag.consumed_eval_failed(DECISIONS[3]) is False


# ---------------------------------------------------------------------------
# Full aggregate — all rows, no filters
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_pair_count_and_direction_agreement():
    result = _agg()
    assert result["pair_count"] == 2
    # NVDA a2: BUY vs BUY agree; AMD a1: BUY vs SELL disagree ⇒ 1/2.
    assert result["direction_agreement"]["all"] == pytest.approx(0.5)
    # excluding_fail drops the AMD pair (r5 consumed a fail brief) ⇒ NVDA
    # alone agrees ⇒ 1/1.
    assert result["pair_count_excluding_fail"] == 1
    assert result["direction_agreement"]["excluding_fail"] == pytest.approx(1.0)


@pytest.mark.unit
def test_brief_arm_hit_rates_and_excess_returns():
    m = _agg()["arms"]["brief"]["all"]
    # brief rows used: r3 (BUY), r5 (BUY), r8 (HOLD — excluded from returns).
    assert (m["n_rows"], m["n_buy"], m["n_hold"]) == (3, 2, 1)
    # d1: r3 0.02>0.01 hit, r5 0.03>0.01 hit ⇒ 2/2; excess mean =
    # ((0.02−0.01) + (0.03−0.01)) / 2 = (0.01 + 0.02)/2 = 0.015.
    assert m["hit_n"]["d1"] == 2
    assert m["hit_rate"]["d1"] == pytest.approx(1.0)
    assert m["excess_return"]["d1"] == pytest.approx(0.015)
    # d5: only r3 has both numbers (0.05 vs 0.01) ⇒ 1/1 hit, excess 0.04.
    assert m["hit_n"]["d5"] == 1
    assert m["excess_return"]["d5"] == pytest.approx(0.04)
    # d20 never computable ⇒ empty denominator, None metrics.
    assert m["hit_n"]["d20"] == 0
    assert m["hit_rate"]["d20"] is None and m["excess_return"]["d20"] is None


@pytest.mark.unit
def test_feeds_arm_sell_negation():
    m = _agg()["arms"]["feeds"]["all"]
    # feeds rows: r4 (BUY), r6 (SELL), r9 (SELL).
    # d1 hits: r4 0.00>0.01? no. r6 SELL −0.02<0.01 hit. r9 SELL 0.02<0.01? no.
    # ⇒ 1/3. excess (BUY r−b, SELL b−r): (0.00−0.01) + (0.01−(−0.02)) +
    # (0.01−0.02) = −0.01 + 0.03 − 0.01 = 0.01; mean = 0.01/3.
    assert m["hit_n"]["d1"] == 3
    assert m["hit_rate"]["d1"] == pytest.approx(1 / 3)
    assert m["excess_return"]["d1"] == pytest.approx(0.01 / 3)


@pytest.mark.unit
def test_plan_quality_with_ambiguity_exclusion():
    arms = _agg()["arms"]
    brief = arms["brief"]["all"]["plan_quality"]
    # brief replays: r3 (entry hit, rr 1.5, target first) and r5 (no entry).
    # entry-hit rate 1/2; rr over non-ambiguous with a number = [1.5] ⇒ 1.5;
    # target-first over non-ambiguous entry-hit replays = r3 alone ⇒ 1/1.
    assert brief["n_replays"] == 2
    assert brief["entry_hit_rate"] == pytest.approx(0.5)
    assert brief["mean_realized_rr"] == pytest.approx(1.5)
    assert brief["n_non_ambiguous_rr"] == 1
    assert brief["target_first_share"] == pytest.approx(1.0)
    feeds = arms["feeds"]["all"]["plan_quality"]
    # feeds' only replay (r4) is ambiguous: entry-hit still counts (1/1) but
    # it is excluded from R:R and target-first ⇒ both None.
    assert feeds["n_replays"] == 1
    assert feeds["entry_hit_rate"] == pytest.approx(1.0)
    assert feeds["mean_realized_rr"] is None
    assert feeds["target_first_share"] is None


@pytest.mark.unit
def test_paper_pnl_uses_filled_not_submitted():
    arms = _agg()["arms"]
    # r3 is filled with paper pnl 100.0; r5 is merely submitted so its run
    # contributes nothing even though it has an outcome row.
    assert arms["brief"]["all"]["paper"]["realized_pnl_total"] == pytest.approx(100.0)
    assert arms["brief"]["all"]["paper"]["n_filled_with_pnl"] == 1
    assert arms["feeds"]["all"]["paper"]["realized_pnl_total"] is None


# ---------------------------------------------------------------------------
# Eval weighting, paired-only, preset filter
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_eval_weighted_variant_excludes_consumed_fail_rows_only():
    arms = _agg()["arms"]
    brief_ex = arms["brief"]["excluding_fail"]
    # r5 drops (consumed ticker eval fail); r3 + r8 remain.
    # d1: r3 alone ⇒ hit 1/1, excess 0.02−0.01 = 0.01.
    assert brief_ex["n_rows"] == 2
    assert brief_ex["hit_n"]["d1"] == 1
    assert brief_ex["excess_return"]["d1"] == pytest.approx(0.01)
    # feeds rows recorded fail verdicts without consuming briefs ⇒ identical
    # in both weightings ("warn"/unconsumed shown both ways).
    assert arms["feeds"]["excluding_fail"]["n_rows"] == arms["feeds"]["all"]["n_rows"] == 3


@pytest.mark.unit
def test_paired_only_restricts_to_selected_pairs():
    result = _agg(paired_only=True)
    # Only r3/r4 (NVDA a2) and r5/r6 (AMD a1) remain: the unpaired HOLD (r8)
    # and the unpaired 08-04 SELL (r9) drop out.
    assert result["row_counts"]["used"] == 4
    brief = result["arms"]["brief"]["all"]
    assert (brief["n_rows"], brief["n_hold"]) == (2, 0)
    feeds = result["arms"]["feeds"]["all"]
    # feeds d1 now r4 miss + r6 hit ⇒ 1/2; excess mean = (−0.01 + 0.03)/2 = 0.01.
    assert feeds["hit_rate"]["d1"] == pytest.approx(0.5)
    assert feeds["excess_return"]["d1"] == pytest.approx(0.01)
    # Pair-based numbers are unchanged by the toggle.
    assert result["pair_count"] == 2
    assert result["direction_agreement"]["all"] == pytest.approx(0.5)


@pytest.mark.unit
def test_preset_filter():
    result = _agg(preset="p1")
    # r9 (preset p2) drops; feeds d1 = r4 miss + r6 hit ⇒ 1/2, excess 0.01.
    feeds = result["arms"]["feeds"]["all"]
    assert feeds["hit_n"]["d1"] == 2
    assert feeds["hit_rate"]["d1"] == pytest.approx(0.5)
    assert feeds["excess_return"]["d1"] == pytest.approx(0.01)
    # The preset roster is computed over the unfiltered ledger.
    assert result["presets"] == ["p1", "p2"]


# ---------------------------------------------------------------------------
# Clustered / stratified views + caveats
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_per_ticker_clustering():
    by_ticker = _agg()["by_ticker"]
    assert set(by_ticker) == {"NVDA", "AMD", "MSFT"}  # TSLA excluded entirely
    # NVDA cluster: brief r3 (hit, excess 0.01); feeds r4 + r9 (both misses,
    # excess mean = (−0.01 + −0.01)/2 = −0.01).
    nvda_brief = by_ticker["NVDA"]["brief"]["all"]
    assert nvda_brief["hit_rate"]["d1"] == pytest.approx(1.0)
    assert nvda_brief["excess_return"]["d1"] == pytest.approx(0.01)
    nvda_feeds = by_ticker["NVDA"]["feeds"]["all"]
    assert nvda_feeds["hit_rate"]["d1"] == pytest.approx(0.0)
    assert nvda_feeds["excess_return"]["d1"] == pytest.approx(-0.01)
    # AMD cluster: feeds r6 alone ⇒ SELL excess b − r = 0.03.
    assert by_ticker["AMD"]["feeds"]["all"]["excess_return"]["d1"] == pytest.approx(0.03)


@pytest.mark.unit
def test_per_date_stratification():
    by_date = _agg()["by_date"]
    assert set(by_date) == {"2026-08-03", "2026-08-04"}
    # 08-04 stratum holds only r9: feeds SELL miss, excess −0.01; brief empty.
    stratum = by_date["2026-08-04"]
    assert stratum["feeds"]["all"]["hit_rate"]["d1"] == pytest.approx(0.0)
    assert stratum["feeds"]["all"]["excess_return"]["d1"] == pytest.approx(-0.01)
    assert stratum["brief"]["all"]["n_rows"] == 0
    # 08-03 stratum: feeds r4 + r6 ⇒ hit 1/2, excess (−0.01 + 0.03)/2 = 0.01.
    assert by_date["2026-08-03"]["feeds"]["all"]["excess_return"]["d1"] == pytest.approx(0.01)


@pytest.mark.unit
def test_caveats_ship_with_the_numbers():
    result = _agg()
    assert result["caveats"] == list(ag.CAVEATS)
    joined = " ".join(result["caveats"])
    # The contract's four caveats: conditionality, non-independence, dedup
    # pair counting, and the paper-P&L / benchmark provenance note.
    for fragment in ("Conditional comparison", "not independent", "deduplicated", "benchmark_map"):
        assert fragment in joined


@pytest.mark.unit
def test_empty_ledgers_produce_empty_but_valid_aggregate():
    result = ag.compute_ab_aggregates([], [], [])
    assert result["pair_count"] == 0
    assert result["direction_agreement"]["all"] is None
    assert result["arms"]["brief"]["all"]["n_rows"] == 0
    assert result["arms"]["brief"]["all"]["hit_rate"]["d1"] is None


@pytest.mark.unit
def test_read_jsonl_tolerates_missing_and_junk(tmp_path):
    assert ag.read_jsonl(tmp_path / "absent.jsonl") == []
    path = tmp_path / "decisions.jsonl"
    path.write_text('{"run_id": "ok"}\nnot json\n[1,2]\n\n', encoding="utf-8")
    assert ag.read_jsonl(path) == [{"run_id": "ok"}]


# ---------------------------------------------------------------------------
# Execution quality (execution replay — 实盘口径) and the paper block counts
# ---------------------------------------------------------------------------


def _execution(*, filled=False, below=False, unread=False, closed=False, fill=None,
               stop=False, target=False, ambiguous=False, rr=None):
    return {
        "session_date": "2026-08-04", "entry_filled": filled, "below_entry_zone": below,
        "session_unread": unread, "session_closed": closed, "fill_price": fill,
        "stop_hit_first": stop, "target_hit_first": target, "ambiguous": ambiguous,
        "realized_rr": rr,
    }


EXECUTIONS = {
    "e1": _execution(closed=True),  # market closed: the order placed nothing
    "e2": _execution(unread=True),  # unknown: neither a fill nor a miss
    "e3": _execution(below=True),  # S8a skipped it
    "e4": _execution(),  # the limit was never reached
    "e5": _execution(filled=True, fill=99.6, target=True, rr=1.5),
    "e6": _execution(filled=True, fill=99.0, stop=True, rr=-1.0),
    "e7": _execution(filled=True, fill=99.8, stop=True, target=True, ambiguous=True),
    "e8": _execution(filled=True, fill=99.5),  # still open: no R yet
    "e9": _execution(filled=True, fill=98.0, target=True, rr=2.5),
}


def test_execution_quality_leaves_closed_and_unread_sessions_out_of_the_rates():
    """Ledger contract "execution quality", by hand over e1..e9 (BUY, valid
    plan): closed 1, unread 1, so 7 are known; filled e5..e9 = 5 ⇒ fill rate
    5/7; S8a blocks 1 (e3); ambiguous 1 (e7); R over e5, e6, e9 =
    [1.5, −1.0, 2.5] ⇒ mean 1.0, median 1.5 (e7 ambiguous, e8 open). A
    replay on an invalid plan or a HOLD row (poison R 9.0) never enters."""
    rows = [{"run_id": k, "decision": "BUY", "plan_valid": True} for k in EXECUTIONS]
    rows += [{"run_id": "invalid", "decision": "BUY", "plan_valid": False},
             {"run_id": "hold", "decision": "HOLD", "plan_valid": True}]
    poison = _execution(filled=True, fill=90.0, target=True, rr=9.0)
    outcomes = {k: {"execution_replay": v} for k, v in EXECUTIONS.items()}
    outcomes |= {"invalid": {"execution_replay": poison}, "hold": {"execution_replay": poison}}
    quality = ag.compute_metrics(rows, outcomes, {})["execution_quality"]
    assert quality == {
        "n_replays": 9, "n_session_closed": 1, "n_session_unread": 1, "n_known": 7,
        "n_filled": 5, "fill_rate": pytest.approx(5 / 7), "n_below_entry_zone": 1,
        "n_ambiguous": 1, "n_rr": 3, "mean_realized_rr": pytest.approx(1.0),
        "median_realized_rr": pytest.approx(1.5),
    }
    # The plan replay is its own block: none of these rows carries one.
    assert ag.compute_metrics(rows, outcomes, {})["plan_quality"]["n_replays"] == 0


def test_execution_quality_is_empty_without_replays():
    quality = ag.compute_metrics([{"run_id": "r", "decision": "BUY", "plan_valid": True}], {}, {})[
        "execution_quality"]
    assert (quality["n_replays"], quality["fill_rate"], quality["mean_realized_rr"],
            quality["median_realized_rr"]) == (0, None, None, None)


def test_paper_block_counts_closed_and_open_filled_rows():
    """p1 closed +100, p2 open −20 (both filled) ⇒ total 80, mean 40, 1/1;
    p3's block on a merely submitted row never counts."""
    rows = [{"run_id": k, "decision": "BUY"} for k in ("p1", "p2", "p3")]
    outcomes = {"p1": {"paper": {"realized_pnl": 100.0, "closed": True}},
                "p2": {"paper": {"realized_pnl": -20.0, "closed": False}},
                "p3": {"paper": {"realized_pnl": 999.0, "closed": True}}}
    states = {"p1": {"state": "filled"}, "p2": {"state": "filled"}, "p3": {"state": "submitted"}}
    paper = ag.compute_metrics(rows, outcomes, states)["paper"]
    assert paper == {"n_filled_with_pnl": 2, "n_closed": 1, "n_open": 1,
                     "realized_pnl_total": pytest.approx(80.0), "realized_pnl_mean": pytest.approx(40.0)}


def test_ab_aggregate_carries_execution_quality_per_arm_through_pair_selection():
    """The fixture's selected NVDA brief row (r3) gets a filled target replay;
    the superseded r1 a poison one — only r3's reaches the brief arm."""
    outcomes = [dict(o) for o in OUTCOMES]
    for o in outcomes:
        if o["run_id"] == "2026-08-03-us-NVDA-brief-2" and o["settled_at"] == "2026-08-10T12:00:00Z":
            o["execution_replay"] = _execution(filled=True, fill=99.6, target=True, rr=1.2)
        if o["run_id"] == "2026-08-03-us-NVDA-brief-1":
            o["execution_replay"] = _execution(filled=True, fill=99.6, target=True, rr=9.0)
    result = ag.compute_ab_aggregates(DECISIONS, ORDERS, outcomes)
    quality = result["arms"]["brief"]["all"]["execution_quality"]
    assert (quality["n_replays"], quality["mean_realized_rr"]) == (1, pytest.approx(1.2))
    assert result["arms"]["brief"]["all"]["paper"]["n_closed"] == 1  # r3's closed +100 block


# ---------------------------------------------------------------------------
# The pages' render functions (webui/static), run under node
# ---------------------------------------------------------------------------


def _run_page_js(script, page="pipeline.js"):
    import json
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    js = (Path(__file__).resolve().parent.parent / "webui" / "static" / page).read_text(encoding="utf-8")
    constants, functions = {
        "pipeline.js": (
            ("STAGE_LABEL", "FINAL_LABEL", "PROV", "CODE_LABEL", "DECLINED"),
            ("esc", "pct", "num", "rrText", "planReplayText", "execReplayText", "outcomeCell", "metricsTable",
             "holdBadge", "holdCondition", "planCell", "finalBadge", "provBadge", "codeText", "codeLabel", "funnelRow",
             "renderHalt", "refreshHalt", "toggleHalt", "showPage")),
        "app.js": ((), ("refreshHaltBanner",)),
    }[page]
    parts = []
    for name in constants:
        start = js.index(f"const {name} = {{")
        parts.append(js[start:js.index("};\n", start) + 2])
    for name in functions:
        start = js.index(f"function {name}(")
        start -= len("async ") * js[:start].endswith("async ")
        line = js[start:js.index("\n", start)]
        one_line = line.rstrip().endswith("}") and line.count("{") == line.count("}")
        parts.append(line if one_line else js[start:js.index("\n}\n", start) + 2])
    out = subprocess.run([node, "-e", "\n".join(parts) + "\n" + script],
                         capture_output=True, text=True, check=True, timeout=30)
    return json.loads(out.stdout)


def test_decisions_outcome_cell_labels_plan_execution_and_paper_apart():
    cases = {
        "full": {"returns": {}, "benchmark_returns": {},
                 "plan_replay": {"entry_hit": True, "stop_hit_first": False, "target_hit_first": True,
                                 "ambiguous": False, "realized_rr": 1.5},
                 "execution_replay": EXECUTIONS["e6"], "paper": {"realized_pnl": 340.91, "closed": True}},
        **{k: {"execution_replay": EXECUTIONS[k]} for k in ("e1", "e2", "e3", "e4", "e7", "e8")},
        "open_paper": {"paper": {"realized_pnl": -12.5, "closed": False}},
    }
    import json

    cells = _run_page_js(f"const cases = {json.dumps(cases)};\n"
                         "const out = {}; for (const k in cases) out[k] = outcomeCell(cases[k]);\n"
                         "console.log(JSON.stringify(out));")
    assert cells["full"].split("<br>")[1:] == ["计划 target 1.50R", "实盘 成交 @99.00 → stop -1.00R",
                                                "paper 340.91 已平仓</span>"]
    assert "实盘 休市（未下单）" in cells["e1"]
    assert "实盘 session 未读到" in cells["e2"]
    assert "实盘 S8a 拦截" in cells["e3"]
    assert "实盘 未成交" in cells["e4"]
    assert "实盘 成交 @99.80 → ambiguous</span>" in cells["e7"]  # no R for an ambiguous replay
    assert "实盘 成交 @99.50 → 持仓中" in cells["e8"]
    assert "paper -12.50 持仓中" in cells["open_paper"]


# ---------------------------------------------------------------------------
# What a HOLD means (specs/webui-pages.md page 5)
# ---------------------------------------------------------------------------

FIRST, CLOSE = "2026-12-01-us-MSFT-entry", "2026-12-04-us-MSFT-close-1"
SAME_DAY, LATER = "2026-12-04-us-MSFT-entry", "2026-12-07-us-MSFT-entry"


def _ledger(cid, day, status, qty=None, **fields):
    return {"kind": "refresh", "client_order_id": cid, "written_at": f"{day}T00:30:00Z", "broker_status": status,
            "filled_qty": qty, "dry_run": False, "ticker": "MSFT",
            "order_kind": "close" if "-close-" in cid else "bracket", **fields}


def _sent(cid, at="14:45"):
    return _ledger(cid, cid[:10], "pending_new", kind="submitted", written_at=f"{cid[:10]}T{at}:00Z")


def _done(cid, day):
    return _ledger(cid, day, "filled", 16.0)


BOUGHT = [_sent(FIRST), _done(FIRST, "2026-12-02")]
PART_FILLED = [{**_sent(FIRST), "broker_status": "partially_filled"}]  # the answer to a submit has no quantity
STOPPED = _done(f"{FIRST}-stop", "2026-12-04")
CLOSED = [_sent(CLOSE), _done(CLOSE, "2026-12-05")]
AGAIN = [_sent(LATER), _done(LATER, "2026-12-08")]


@pytest.mark.unit
@pytest.mark.parametrize(("rows", "held"), [
    ([], False),  # never bought
    ([_sent(FIRST)], False),  # not filled as far as the ledger knows
    (BOUGHT, True),
    ([_sent(FIRST), _ledger(FIRST, "2026-12-02", "canceled", 0.0)], False),
    ([_sent(FIRST), _ledger(FIRST, "2026-12-02", "canceled", 4.0)], True),  # filled in part, the rest canceled
    (PART_FILLED, True),
    ([{**row, "dry_run": True} for row in BOUGHT], False),
    ([{**row, "ticker": "AMD"} for row in BOUGHT], False),
    ([*BOUGHT, STOPPED], False),
    ([*BOUGHT, _done(f"{FIRST}-target", "2026-12-04")], False),
    ([*BOUGHT, _ledger(f"{FIRST}-stop", "2026-12-04", "partially_filled", 3.0)], True),
    ([*BOUGHT, _ledger(f"{FIRST}-target", "2026-12-04", "canceled", 0.0)], True),
    ([*BOUGHT, _done(f"{FIRST}-stop", "2026-12-11")], True),  # sold after the decision
    ([*BOUGHT, *CLOSED], False),
    ([*BOUGHT, _sent(CLOSE), _ledger(CLOSE, "2026-12-05", "canceled", 0.0)], True),
    ([*BOUGHT, *CLOSED, *AGAIN], True),
    ([*BOUGHT, *AGAIN, _done(f"{LATER}-stop", "2026-12-09")], True),  # the first tranche is left
    # Sold and bought again on one day, both fills read the next morning; and the reverse.
    ([*BOUGHT, _sent(CLOSE), _sent(SAME_DAY, "16:00"), _done(CLOSE, "2026-12-05"), _done(SAME_DAY, "2026-12-05")], True),
    ([_sent(SAME_DAY), _sent(CLOSE, "16:00"), _done(CLOSE, "2026-12-05"), _done(SAME_DAY, "2026-12-05")], False),
])
def test_held_at_reads_the_ledger_as_of_the_decision(rows, held):
    assert ag.held_at(rows, "MSFT", "2026-12-10T10:40:00Z") is held
    assert ag.held_at(rows[::-1], "MSFT", "2026-12-10T10:40:00Z") is held  # written_at orders the rows, not their place


@pytest.mark.unit
@pytest.mark.parametrize("rows", [
    [_sent(FIRST)], PART_FILLED, BOUGHT, [*BOUGHT, STOPPED], [*BOUGHT, *CLOSED], [*BOUGHT, *CLOSED, *AGAIN],
])
def test_held_at_agrees_with_the_adapters_tranche_count(rows):
    """The web UI may not import the broker module, so the rule stands twice."""
    from pipeline.execution_adapter import count_tranches

    assert ag.held_at(rows, "MSFT", "2026-12-10T10:40:00Z") is (count_tranches(rows, "MSFT") > 0)


@pytest.mark.unit
def test_a_sale_before_the_ledger_had_leg_fills_is_not_known():
    entry = "2026-11-06-us-MSFT-entry"
    rows = [_sent(entry), _done(entry, "2026-11-09"), _done(f"{entry}-stop", "2026-11-30")]
    assert ag.held_at(rows, "MSFT", "2026-11-24T10:40:00Z") is None  # it had been sold on 11-17
    assert ag.held_at(rows, "MSFT", "2026-12-01T10:40:00Z") is False
    assert ag.held_at(rows, "AMD", "2026-11-24T10:40:00Z") is False


@pytest.mark.unit
@pytest.mark.parametrize(("action", "fields", "orders", "view"), [
    ("HOLD", {}, [], ("不买", "a close above 100", None)),
    ("HOLD", {}, BOUGHT, ("继续持有", "a close above 100", None)),
    ("HOLD", {"position_unknown": True}, BOUGHT, ("不操作", "a close above 100", None)),
    ("HOLD", {"plan": {"action": "HOLD", "invalidation": None}}, [], ("不买", None, None)),
    ("SELL", {}, [], ("不买", "a close above 100", None)),  # stay out, as the HOLD says
    ("SELL", {}, BOUGHT, ("继续持有", None, "SELL")),  # the text says when selling would be wrong
    ("SELL", {"position_unknown": True}, [], ("不操作", None, "SELL")),
    ("BUY", {}, [], ("不买", None, "BUY")),
    (None, {"plan": None}, [], ("不买", None, None)),
])
def test_hold_view_words_and_condition(action, fields, orders, view):
    row = {"decision": "HOLD", "ticker": "MSFT", "decided_at": "2026-12-10T10:40:00Z",
           "plan": {"action": action, "invalidation": " a close above 100 "}, **fields}
    assert ag.hold_view(row, orders) == dict(zip(("label", "condition", "declined"), view, strict=True))
    assert ag.hold_view({**row, "decision": "BUY"}, orders) is None


HALT_JS = """
const els = {}, $ = (id) => els[id] ??= {classList: {toggle() {}}};
const document = {querySelectorAll: () => []}, LOADERS = {}, shown = [];
const fail = () => { throw new Error("no answer"); };
"""


@pytest.mark.parametrize("page, script, read", [
    ("pipeline.html", "pipeline.js", "showPage('status')"), ("index.html", "app.js", "refreshHaltBanner()")])
def test_every_page_shows_the_halt_state_or_that_it_is_unknown(page, script, read):
    """An unknown state looks like no other, also on a page just opened."""
    from pathlib import Path

    html = (Path(__file__).resolve().parent.parent / "webui" / "static" / page).read_text(encoding="utf-8")
    for name in ("haltBanner", "haltUnknown"):
        assert f'<div id="{name}" class="halt-banner" hidden>' in html
    out = _run_page_js(
        HALT_JS + "let halted = null, state;\n"
        "const api = async () => state === null ? fail() : {halted: state};\n"
        f"(async () => {{ for (state of [null, true, null, false]) {{ {read}; await new Promise((done) => setTimeout(done));\n"
        "  shown.push([$('#haltBanner').hidden, $('#haltUnknown').hidden || $('#haltUnknown').textContent, els['#haltToggle']?.textContent]);\n"
        "} console.log(JSON.stringify(shown)); })();", script)
    unknown = [True, "⚠ EXECUTION_HALT 状态未知：no answer"]
    on, off = ("解除 HALT", "启用 HALT") if script == "pipeline.js" else (None, None)
    assert out == [[*unknown, off], [False, True, on], [*unknown, off], [True, True, off]]


@pytest.mark.parametrize("before, verb", [(False, "启用"), (True, "解除"), (None, "启用")])
@pytest.mark.parametrize("server, fails, after", [
    ("file = JSON.parse(post.body).halted", False, lambda before: not before),
    ("fail()", True, bool),  # refused: the state is read again
    ("file = !file; fail()", True, lambda before: not before),  # done, but the answer was lost
    ("down = true; fail()", True, lambda before: None),  # nor can it be read again
])
def test_the_halt_switch_shows_the_state_it_left(before, verb, server, fails, after):
    import json

    out = _run_page_js(
        HALT_JS + f"let halted = {json.dumps(before)}, file = !!halted, down = false;\n"
        "const window = {confirm: () => true, alert: (text) => shown.push(text)};\n"
        f"const api = async (path, post) => {{ if (post) {{ {server}; }} return down ? fail() : {{halted: file}}; }};\n"
        "toggleHalt().then(() => console.log(JSON.stringify([shown, halted])));")
    assert out == [[f"{verb} HALT 出错，请核对当前状态：no answer"] * fails, after(before)]


def test_the_pages_show_a_holds_wording_and_condition():
    import json

    def hold(label="不买", condition=None, declined=None):
        return {"label": label, "condition": condition, "declined": declined}

    plan = {"entry_zone": [99, 100], "stop": 90, "targets": [110]}
    rows = {
        "condition": {"hold": hold(condition="a close > 100"), "plan": plan, "plan_valid": True},
        "invalid": {"hold": hold(condition="a close > 100"), "plan": plan, "plan_valid": False},
        "none": {"hold": hold(), "plan": None},
        "buy": {"hold": hold(declined="BUY"), "plan": plan, "plan_valid": True},
        "sell": {"hold": hold("继续持有", declined="SELL"), "plan": plan, "plan_valid": False},
        "order": {"hold": None, "plan": plan, "plan_valid": True},
    }
    stop = {"stage": "decide", "code": "HOLD", "reason": "HOLD (PM: <Hold>)", "provenance": "recorded"}
    ticker = {"ticker": "MSFT", "layer": "core", "furthest_stage": "decide", "final": "excluded", "stop": stop}
    out = _run_page_js(
        f"const rows = {json.dumps(rows)}, t = {json.dumps(ticker)}; let funnelHolds;\n"
        "const out = {plan: {}, funnel: {}};\n"
        "for (const k in rows) { out.plan[k] = planCell(rows[k]); funnelHolds = {MSFT: rows[k].hold}; out.funnel[k] = funnelRow(t); }\n"
        "console.log(JSON.stringify(out));")
    page, funnel = out["plan"], out["funnel"]
    assert ">改变看法的条件：a close &gt; 100</td>" in page["condition"]
    assert ">改变看法的条件：a close &gt; 100 ⚠invalid</td>" in page["invalid"]
    assert ">未写明改变看法的条件</td>" in page["none"]
    assert ">99–100 / stop 90 / tgt 110<br>买入计划，未采纳</td>" in page["buy"]
    assert ">99–100 / stop 90 / tgt 110 ⚠invalid<br>卖出计划，未采纳</td>" in page["sell"]
    assert ">99–100 / stop 90 / tgt 110</td>" in page["order"]
    assert 'title="HOLD">不买<' in funnel["condition"] and ">改变看法的条件：a close &gt; 100</td>" in funnel["condition"]
    assert ">买入计划，未采纳：HOLD (PM: &lt;Hold&gt;)</td>" in funnel["buy"]
    assert 'title="HOLD">继续持有<' in funnel["sell"] and ">卖出计划，未采纳：HOLD" in funnel["sell"]
    assert "不下单（HOLD）" in funnel["order"] and ">HOLD (PM: &lt;Hold&gt;)</td>" in funnel["order"]  # no such decision row


def test_ab_table_renders_the_three_sources_as_separate_sections():
    import json

    rows = [{"run_id": k, "decision": "BUY", "plan_valid": True} for k in EXECUTIONS]
    metrics = ag.compute_metrics(rows, {k: {"execution_replay": v} for k, v in EXECUTIONS.items()}, {})
    html = _run_page_js(f"const m = {json.dumps(metrics)};\n"
                        "console.log(JSON.stringify(metricsTable({brief: {all: m}, feeds: {all: {}}}, 'all')));")
    plan = html.index("计划口径 plan replay")
    execution = html.index("实盘口径 execution replay")
    paper = html.index("paper（券商实际成交")
    assert plan < execution < paper
    block = html[execution:paper]
    assert '<td class="mono">71.4%（5/7）</td>' in block
    assert '<td class="mono">9（1 / 1）</td>' in block
    assert '<td class="mono">1.00 / 1.50（3）</td>' in block
    assert "S8a below-entry-zone 拦截数</td><td class=\"mono\">1</td>" in block

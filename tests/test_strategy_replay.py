"""Research-only replay comparison — specs/daily-review.md R4."""

import json
from datetime import date

import pytest

from devtools import strategy_replay as sr
from pipeline.common import sha256_text
from pipeline.contracts.ledger import DecisionRecord
from tests.test_execution_adapter import BUY_PLAN, make_config, write_decision

HALF_R_PLAN = {**BUY_PLAN, "targets": [105.0]}  # limit 100, stop 90: first target at 0.5 R


def brief(cfg, ticker, day, impact):
    """A ticker brief on disk and the ledger's reference to it."""
    text = f"## Risks\n\n- x\n\n**Impact**: {impact} — why.\n"
    path = cfg.ticker_brief_dir / ticker / f"{day}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return {"path": f"{ticker}/{day}.md", "generated_at": f"{day}T10:00:00Z", "sha256": sha256_text(text)}


def settle(cfg, row, rr=None, settled="2026-11-20T10:00:00Z", **fields):
    """An outcome row: filled at the limit; a target or stop when ``rr`` is given."""
    replay = {"session_date": row["date"], "entry_filled": True, "below_entry_zone": False, "fill_price": 100.0,
              "stop_hit_first": rr is not None and rr < 0, "target_hit_first": rr is not None and rr > 0,
              "ambiguous": False, "realized_rr": rr, **fields}
    cfg.ledger_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.ledger_dir / "outcomes.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"run_id": row["run_id"], "settled_at": settled, "execution_replay": replay}) + "\n")


def add_attempt(cfg, row, n, decided, **fields):
    """Both arms of pair attempt ``n`` on ``row``'s slot, decided at ``decided``
    (``write_decision`` stamps every row 2026-08-07); returns the brief row."""
    slot = f"{row['date']}-us-{row['ticker']}"
    arms = [{**row, "run_id": f"{slot}-{arm}-{n}", "pair_id": f"{slot}-a{n}", "arm": arm, "decided_at": decided,
             **fields} for arm in ("brief", "feeds")]
    with open(cfg.ledger_dir / "decisions.jsonl", "a", encoding="utf-8") as handle:
        handle.writelines(json.dumps(arm) + "\n" for arm in arms)
    return arms[0]


def rows(cfg, name):
    return [json.loads(line) for line in (cfg.ledger_dir / f"{name}.jsonl").read_text().splitlines()]


def compare(cfg, **kw):
    return sr.compare(rows(cfg, "decisions"), rows(cfg, "outcomes"), cfg, **kw)


@pytest.fixture
def ledger(tmp_path):
    """Four closed trades: +10 %, −10 %, +5 %, −10 %."""
    cfg = make_config(tmp_path)

    def buy(ticker, day, impact=None, **kw):
        ref = brief(cfg, ticker, day, impact) if impact else None
        return write_decision(cfg, ticker=ticker, date_iso=day, ticker_brief=ref, **kw)

    settle(cfg, buy("NVDA", "2026-11-02", "bullish"), 1.0)
    settle(cfg, buy("MU", "2026-11-03", "mixed"), -1.0)
    settle(cfg, buy("AMD", "2026-11-04", "neutral", plan=HALF_R_PLAN), 0.5)
    settle(cfg, buy("TSLA", "2026-11-05", ticker_v="missing"), -1.0)
    return cfg, buy


@pytest.mark.unit
def test_the_variants_periods_and_eval_scopes(ledger):
    cfg, _buy = ledger
    report = compare(cfg)
    any_eval = report["results"]["any_eval"]
    assert any_eval["all"]["whole"] == {"n": 4, "wins": 2, "win_rate_pct": 50.0, "mean_win_pct": 7.5,
                                        "mean_return_pct": -1.25}
    assert any_eval["s8c_non_mixed"]["whole"]["n"] == 2 and any_eval["s8c_non_mixed"]["whole"]["mean_win_pct"] == 7.5
    assert any_eval["s8c_non_mixed_1r"]["whole"]["mean_return_pct"] == 10.0  # AMD's 0.5 R target is out
    assert any_eval["no_brief_reference"]["whole"] == {"n": 1, "wins": 0, "win_rate_pct": 0.0, "mean_win_pct": None,
                                                       "mean_return_pct": -10.0}
    assert report["split"] == "2026-11-04"
    assert [any_eval["all"][p]["n"] for p in ("before_split", "from_split")] == [2, 2]
    assert any_eval["no_brief_reference"]["before_split"]["win_rate_pct"] is None  # no data, not 0 %
    assert report["results"]["without_missing_eval"]["all"]["whole"]["n"] == 3
    assert report["closed_with_missing_eval"] == 1
    assert report["closed_by_brief"] == {"absent": 1, "mixed": 1, "non-mixed": 2}
    net = compare(cfg, cost_bps=100)["results"]["any_eval"]["all"]["whole"]
    assert (net["mean_win_pct"], net["mean_return_pct"]) == (6.5, -2.25)


@pytest.mark.unit
def test_only_a_closed_replay_enters_a_rate(ledger):
    cfg, buy = ledger
    day = "2026-11-06"
    nothing = {"entry_filled": False, "fill_price": None}
    settle(cfg, buy("UNF", day), **nothing)
    settle(cfg, buy("SHUT", day), session_closed=True, **nothing)
    settle(cfg, buy("HOLE", day), session_unread=True, **nothing)
    settle(cfg, buy("AMB", day), ambiguous=True)
    settle(cfg, buy("OPEN", day))
    settle(cfg, buy("BAD", day), 1.0, fill_price=None)
    buy("NONE", day)
    report = compare(cfg)
    assert report["states"] == {"ambiguous": 1, "closed": 4, "no-replay": 1, "open": 1, "session-closed": 1,
                                "session-unread": 1, "unfilled": 1, "unusable": 1}
    assert report["results"]["any_eval"]["all"]["whole"]["n"] == 4


@pytest.mark.unit
def test_the_sample_is_the_latest_scheduled_us_brief_buy(ledger):
    cfg, buy = ledger
    day = "2026-11-06"
    settle(cfg, buy("MAN", day, trigger="manual"), 1.0)
    settle(cfg, buy("FEED", day, arm="feeds"), 1.0)
    settle(cfg, buy("INV", day, plan_valid=False), 1.0)
    settle(cfg, buy("DIFF", day, decision="HOLD"), 1.0)  # a PM Hold over a Trader BUY
    settle(cfg, buy("FLIP", day), 1.0)
    buy("FLIP", day, n=2, plan=None)  # the rerun said HOLD: the first BUY is superseded
    assert compare(cfg)["plans"] == 4


@pytest.mark.unit
def test_a_brief_counts_only_inside_its_directory_with_a_matching_hash(tmp_path):
    cfg = make_config(tmp_path)
    day = "2026-11-02"

    def state(ref):
        return sr.brief_state(DecisionRecord.parse_lenient(write_decision(cfg, date_iso=day, ticker_brief=ref)), cfg)

    ref = brief(cfg, "NVDA", day, "bullish")
    assert state(ref) == "non-mixed" and state(None) == "absent"
    assert state(brief(cfg, "MU", day, "mixed")) == "mixed"
    outside = cfg.state_dir / "outside.md"
    outside.write_bytes((cfg.ticker_brief_dir / ref["path"]).read_bytes())
    assert state({**ref, "path": "../outside.md"}) == "unverified"  # the hash matches, the place does not
    assert state({**ref, "path": str(outside)}) == "unverified"
    assert state({**ref, "path": "NVDA/gone.md"}) == "unverified"
    (cfg.ticker_brief_dir / ref["path"]).write_text("rewritten since", encoding="utf-8")
    assert state(ref) == "unverified"


@pytest.mark.unit
def test_until_ignores_later_decisions_and_later_settlements(ledger):
    cfg, _buy = ledger
    first = rows(cfg, "decisions")[0]
    settle(cfg, first, -1.0, settled="2026-12-10T10:00:00Z")  # a later re-settle
    assert compare(cfg)["results"]["any_eval"]["all"]["whole"]["wins"] == 1
    report = compare(cfg, until=date(2026, 11, 20))
    assert report["results"]["any_eval"]["all"]["whole"]["wins"] == 2
    assert compare(cfg, until=date(2026, 11, 3))["plans"] == 2


@pytest.mark.unit
@pytest.mark.parametrize("pair", [{}, {"pair_id": None}], ids=["paired", "unpaired"])
@pytest.mark.parametrize("change", [{"decision": "HOLD", "plan": None}, {}], ids=["hold", "buy"])
def test_a_later_rerun_of_an_old_slot_leaves_the_bounded_report_unchanged(ledger, pair, change):
    cfg, _buy = ledger
    until = date(2026, 11, 20)
    slot = {**rows(cfg, "decisions")[0], "ticker": "AVGO"}
    settle(cfg, add_attempt(cfg, slot, 1, "2026-11-02T14:00:00Z", **pair), 1.0)
    bounded = compare(cfg, until=until)
    assert bounded["states"] == {"closed": 5} and bounded["results"]["any_eval"]["all"]["whole"]["wins"] == 3
    rerun = add_attempt(cfg, slot, 2, "2026-12-05T14:00:00Z", **pair, **change)
    settle(cfg, rerun, -1.0, settled="2026-12-10T10:00:00Z")
    assert compare(cfg, until=until) == bounded
    assert compare(cfg)["results"]["any_eval"]["all"]["whole"]["wins"] == 2  # unbounded: the rerun counts


@pytest.mark.unit
@pytest.mark.parametrize("stamp, kept", [
    ("2026-11-20T23:59:59Z", True),
    ("2026-11-21T00:00:00Z", False),
    ("2026-11-21T07:30:00+08:00", True),  # still 11-20 in UTC
    ("2026-11-20T20:00:00-05:00", False),  # already 11-21 in UTC
    ("2026-11-20T12:00:00", False),
    ("junk", False),
    (None, False),
])
def test_until_is_an_inclusive_utc_day_for_both_timestamps(ledger, stamp, kept):
    cfg, _buy = ledger
    first = rows(cfg, "decisions")[0]
    add_attempt(cfg, {**first, "ticker": "AVGO"}, 1, stamp)
    settle(cfg, first, -1.0, settled=stamp)  # replaces the +10 % outcome only when kept
    report = compare(cfg, until=date(2026, 11, 20))
    assert (report["plans"], report["unparseable"]) == (4 + kept, 0)
    assert report["results"]["any_eval"]["all"]["whole"]["wins"] == 2 - kept


@pytest.mark.unit
def test_the_command_reads_only_and_repeats_itself(ledger, capsys, tmp_path):
    cfg, _buy = ledger
    args = ["--ledger-dir", str(cfg.ledger_dir), "--ticker-brief-dir", str(cfg.ticker_brief_dir)]
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert sr.main([*args, "--json"]) == 0
    first = capsys.readouterr().out
    assert sr.main([*args, "--json"]) == 0
    assert capsys.readouterr().out == first and set(json.loads(first)["sha256"]) == {"decisions", "outcomes"}
    assert sr.main(args) == 0
    table = capsys.readouterr().out
    assert "s8c_non_mixed_1r" in table and "without_missing_eval" in table
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert sr.main(["--ledger-dir", str(tmp_path / "none")]) == 1
    with pytest.raises(SystemExit):
        sr.main([*args, "--cost-bps", "nan"])

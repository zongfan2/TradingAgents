"""Decision-funnel snapshot builder — specs/decision-funnel.md R3.

One fixture us slot covers every reconstruction rule; recorded events,
pending execution, cn slots, determinism, backfill and the CLI build on it.
"""

import hashlib
import json
from datetime import date, datetime, timezone

import pytest

from pipeline import funnel
from pipeline.config import PipelineConfig
from pipeline.funnel_events import FunnelEvents, events_path
from tests.test_execution_adapter import (
    BUY_PLAN,
    SELL_PLAN,
    SLOT,
    FakeBroker,
    broker_order,
    live_settings,
    submit_slot,
    write_decision,
)

DAY = date(2026, 10, 23)
D = DAY.isoformat()
BANDS = {"close": 100.0, "mid": 98.0, "upper": 110.0, "lower": 90.0}


def technical(gate="pass"):
    return {"gate": gate, "boll_daily": BANDS, "boll_weekly": BANDS}


def member(ticker, score, entered_on=D):
    return {
        "ticker": ticker, "score": score, "catalyst_type": "earnings",
        "rationale": "r", "citations": ["https://example.com/a"],
        "technical": technical(), "entered_on": entered_on,
        "low_score_streak": 0, "gate_fail_streak": 0,
    }


def on_slot_day():
    return datetime(2026, 10, 23, 13, 45, tzinfo=timezone.utc)  # 09:45 New York


def make_config(tmp_path) -> PipelineConfig:
    return PipelineConfig(state_dir=tmp_path / "state")


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def write_brief(config, ticker, score, verdict=None, session="us", tamper=False):
    path = config.ticker_brief_dir / ticker / f"{D}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        f"---\nas_of_date: {D}\nticker: {ticker}\nsession: {session}\n"
        f"generated_at: {D}T10:00:00Z\ngenerator: test\nsources_count: 1\n"
        f"catalyst_score: {score}\ncatalyst_type: earnings\ncatalyst_window: none\n---\n\nbody\n"
    )
    path.write_text(text, encoding="utf-8")
    if verdict is not None:
        sha = hashlib.sha256(text.encode()).hexdigest()
        write_json(path.with_name(f"{D}.eval.json"), {
            "brief_sha256": "0" * 64 if tamper else sha, "verdict": verdict,
        })
    return path


def write_order(config, ticker, kind, *, dry_run=False, reason=None, status="accepted", arm="brief",
                written_at=f"{D}T13:45:00Z", attempt=1, **overrides):
    row = {
        "run_id": f"{D}-us-{ticker}-{arm}-{attempt}", "written_at": written_at,
        "session": "us", "ticker": ticker, "kind": kind, "dry_run": dry_run,
        "reason": reason, "client_order_id": f"{D}-us-{ticker}-entry",
        "order_kind": None if kind == "skip" else "bracket", "tif": "gtc", "qty": 10,
        "limit_price": 100.0, "stop_price": 90.0, "target_price": 110.0,
        "broker_status": None if kind == "skip" else status, **overrides,
    }
    path = config.ledger_dir / "orders.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def seed_slot(config, *, orders=True):
    """us slot: core AAA (paired, BUY live) + BBB (no brief, no decision);
    opportunity CCC (entered today, BUY, stale-quote), DDD (member, score 5,
    below the trigger), HHH (score 8, eval fail); watch EEE; removed FFF;
    nominees GGG (not in the pool), 0700.HK (wrong session), CCC twice."""
    write_json(config.pool_dir / "us" / f"{D}.json", {
        "as_of_date": D, "session": "us", "generated_at": f"{D}T09:30:00Z",
        "generator": "test", "carried_forward": False,
        "core": [{"ticker": "AAA"}, {"ticker": "BBB"}],
        "opportunity": [
            member("CCC", 8.0), member("DDD", 5.0, "2026-10-20"), member("HHH", 8.0, "2026-10-21"),
        ],
        "watch": [{k: v for k, v in member("EEE", 6.5).items()
                   if k not in ("entered_on", "low_score_streak", "gate_fail_streak")}],
        "removed": [{"ticker": "FFF", "reason": "score<4 for 3 pools", "last_score": 3.0}],
    })
    write_json(config.pool_dir / "us" / f".nomination-cache-{D}.json", {"backend": "claude", "nominations": [
        {"ticker": "CCC", "score": 8.0, "catalyst_type": "earnings"},
        {"ticker": "EEE", "score": 6.5, "catalyst_type": "earnings"},
        {"ticker": "GGG", "score": 3.0, "catalyst_type": "guidance"},
        {"ticker": "0700.HK", "score": 9.0, "catalyst_type": "earnings"},
        {"ticker": "CCC", "score": 8.0, "catalyst_type": "earnings"},
    ]})
    log = config.ticker_brief_dir / "collector.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        f"{D} | us | AAA | 9 | 6.0 | written\n{D} | us | CCC | 9 | 8.0 | written\n"
        f"{D} | cn | CCC | 9 | 8.0 | failed\n2026-10-22 | us | DDD | 1 | 5.0 | failed\n",
        encoding="utf-8",
    )
    write_brief(config, "AAA", 6.0, "pass")
    write_brief(config, "CCC", 8.0, "warn")
    write_brief(config, "DDD", 5.0)
    write_brief(config, "HHH", 8.0, "fail")
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    write_decision(config, ticker="AAA", arm="feeds", date_iso=D, plan=None, decision="HOLD")
    # write_decision writes unpaired rows: make AAA's two arms a pair.
    path = config.ledger_dir / "decisions.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        if row["ticker"] == "AAA":
            row["pair_id"] = f"{D}-us-AAA-a1"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    write_decision(config, ticker="CCC", trigger="catalyst", date_iso=D, plan=BUY_PLAN)
    if orders:
        write_order(config, "AAA", "intent")
        write_order(config, "AAA", "submitted")
        write_order(config, "CCC", "skip", reason="stale-quote")


def ticker_map(snapshot):
    return {entry["ticker"]: entry for entry in snapshot["tickers"]}


def stage(snapshot, ticker, name):
    entry = ticker_map(snapshot)[ticker]["stages"].get(name)
    return None if entry is None else (entry["outcome"], entry["code"], entry["provenance"])


@pytest.mark.unit
def test_backfilled_slot_reconstructs_every_ticker_once(tmp_path):
    config = make_config(tmp_path)
    seed_slot(config)
    snap = funnel.build_snapshot(config, "us", DAY)
    tickers = [entry["ticker"] for entry in snap["tickers"]]
    assert tickers == sorted(set(tickers))
    assert set(tickers) == {"AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH", "0700.HK"}

    # nominate: wrong session, duplicate keeps the passed nomination.
    assert stage(snap, "0700.HK", "nominate") == ("excluded", "wrong-session", "reconstructed")
    assert stage(snap, "CCC", "nominate") == ("passed", "nominated", "reconstructed")
    # pool: layers, removed reason prefix, unrecorded drop cause is unknown.
    assert stage(snap, "AAA", "pool") == ("passed", "core", "reconstructed")
    assert stage(snap, "CCC", "pool") == ("passed", "opportunity-enter", "reconstructed")
    assert stage(snap, "DDD", "pool") == ("passed", "opportunity-stay", "reconstructed")
    assert stage(snap, "EEE", "pool") == ("excluded", "watch", "reconstructed")
    assert stage(snap, "FFF", "pool") == ("excluded", "removed-low-score-streak", "reconstructed")
    assert stage(snap, "GGG", "pool") == ("excluded", None, "unknown")
    # collect: log rows for this slot only; watch is never collected.
    assert stage(snap, "AAA", "collect") == ("passed", "written", "reconstructed")
    assert stage(snap, "DDD", "collect") == ("passed", None, "unknown")  # brief, no log row
    assert stage(snap, "EEE", "collect") == ("excluded", "not-collected-watch", "reconstructed")
    assert stage(snap, "BBB", "collect") is None
    # evaluate: absent brief (core info), below threshold, fail (opportunity excluded).
    assert stage(snap, "BBB", "evaluate") == ("info", "skipped-absent", "reconstructed")
    assert stage(snap, "DDD", "evaluate") == ("excluded", "skipped-below-threshold", "reconstructed")
    assert stage(snap, "HHH", "evaluate") == ("excluded", "fail", "reconstructed")
    assert stage(snap, "CCC", "evaluate") == ("passed", "warn", "reconstructed")
    # trigger
    assert stage(snap, "AAA", "trigger") == ("passed", "core-pair", "reconstructed")
    assert stage(snap, "CCC", "trigger") == ("passed", "catalyst", "reconstructed")
    assert stage(snap, "DDD", "trigger") == ("excluded", "below-threshold", "reconstructed")
    assert stage(snap, "HHH", "trigger") == ("excluded", "eval-fail", "reconstructed")
    assert stage(snap, "BBB", "trigger") == ("info", None, "unknown")
    # decide: both arms kept; the strongest decides.
    aaa = ticker_map(snap)["AAA"]
    assert stage(snap, "AAA", "decide") == ("passed", "BUY", "reconstructed")
    assert [e["details"]["arm"] for e in aaa["stages"]["decide"]["events"]] == ["brief", "feeds"]
    # execute: the brief arm's live order wins over the feeds non-candidate.
    assert stage(snap, "AAA", "execute") == ("passed", "submitted", "reconstructed")
    assert aaa["final"] == "order-live"
    assert {e["code"] for e in aaa["stages"]["execute"]["events"]} == {"submitted", "feeds-arm"}
    ccc = ticker_map(snap)["CCC"]
    assert ccc["stop"] == {
        "stage": "execute", "code": "stale-quote", "reason": "stale-quote",
        "provenance": "reconstructed",
    }
    assert ccc["final"] == "excluded"
    assert ticker_map(snap)["EEE"]["stop"]["stage"] == "pool"
    assert ticker_map(snap)["BBB"]["final"] == "unknown"

    assert snap["counts"]["final"] == {
        "order-live": 1, "order-dry": 0, "excluded": 7, "pending": 0, "unknown": 1,
    }
    context = snap["context"]
    assert context["execute_ran"] is True
    assert context["thresholds"]["trigger"] == 7.0
    assert context["thresholds"]["source"]["trigger"] == "default"
    assert context["inputs"][f"pools/us/{D}.json"]
    assert "ticker_briefs/collector.log#slot" in context["inputs"]


@pytest.mark.unit
def test_backfill_never_invents_a_code(tmp_path):
    """Acceptance 3: a stage the files cannot explain is unknown with a null
    code — never a guessed one."""
    config = make_config(tmp_path)
    seed_slot(config)
    snap = funnel.build_snapshot(config, "us", DAY)
    for entry in snap["tickers"]:
        for record in entry["stages"].values():
            if record["provenance"] == "unknown":
                assert record["code"] is None
            else:
                assert record["code"] is not None


@pytest.mark.unit
def test_recorded_events_take_precedence_per_stage(tmp_path):
    config = make_config(tmp_path)
    seed_slot(config)
    events = FunnelEvents(config.state_dir, "us", DAY, "pool_builder")
    events.emit("pool", "GGG", "excluded", "dropped-low-score", "score 3 < exit 4",
                score=3.0, thresholds={"entry": 6.5, "exit": 4.5})
    events.emit("nominate", None, "info", "nomination-failed", "x")  # ticker-less: context only
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "GGG", "pool") == ("excluded", "dropped-low-score", "recorded")
    assert stage(snap, "GGG", "nominate") == ("passed", "nominated", "reconstructed")
    assert ticker_map(snap)["GGG"]["provenance"] == ["reconstructed", "recorded"]
    assert snap["context"]["thresholds"]["entry"] == 6.5
    assert snap["context"]["thresholds"]["source"]["entry"] == "events"
    assert snap["context"]["nomination_failed"] == "x"
    assert snap["context"]["events"] == 2
    assert None not in ticker_map(snap)


@pytest.mark.unit
def test_us_slot_before_execute_is_pending(tmp_path):
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    snap = funnel.build_snapshot(config, "us", DAY)
    assert ticker_map(snap)["AAA"]["final"] == "pending"
    assert ticker_map(snap)["AAA"]["furthest_stage"] == "decide"
    assert snap["context"]["execute_ran"] is False


@pytest.mark.unit
def test_rejected_and_dry_orders(tmp_path):
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    write_order(config, "AAA", "submitted", dry_run=True)
    write_order(config, "CCC", "submitted", status="rejected")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert ticker_map(snap)["AAA"]["final"] == "order-dry"
    assert stage(snap, "CCC", "execute") == ("excluded", "rejected", "reconstructed")


@pytest.mark.unit
def test_live_order_sticks_over_a_later_dedupe(tmp_path):
    config = make_config(tmp_path)
    seed_slot(config)
    write_order(config, "AAA", "skip", reason="dedupe: already placed")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert ticker_map(snap)["AAA"]["final"] == "order-live"


@pytest.mark.unit
def test_cn_decisions_are_never_executed(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, ticker="0700.HK", session="cn", date_iso=D, plan=BUY_PLAN)
    snap = funnel.build_snapshot(config, "cn", DAY)
    assert stage(snap, "0700.HK", "execute") == ("excluded", "non-us-session", "reconstructed")
    assert snap["context"]["execute_ran"] is False


@pytest.mark.unit
def test_eval_verdict_matches_the_runner_rule(tmp_path):
    """The local revision-bound reader agrees with get_eval_verdict."""
    from tradingagents.dataflows.brief_evals import get_eval_verdict

    config = make_config(tmp_path)
    cases = {"AAA": ("pass", False), "BBB": ("fail", True), "CCC": ("bogus", False), "DDD": (None, False)}
    for ticker, (verdict, tamper) in cases.items():
        path = write_brief(config, ticker, 7.0, verdict, tamper=tamper)
        assert funnel._verdict(funnel._Inputs(config), path) == get_eval_verdict(str(path))


@pytest.mark.unit
def test_snapshot_is_byte_identical_and_ignores_later_appends(tmp_path):
    """Acceptance 2: identical inputs give a byte-identical snapshot; another
    day's ledger/log appends do not change this slot's file."""
    config = make_config(tmp_path)
    seed_slot(config)
    path = funnel.write_snapshot(config, "us", DAY)
    first = path.read_bytes()
    assert funnel.write_snapshot(config, "us", DAY).read_bytes() == first
    write_decision(config, ticker="ZZZ", date_iso="2026-10-24", plan=BUY_PLAN)
    # A later day's refresh re-submission under this slot's run_id.
    write_order(config, "CCC", "submitted", written_at="2026-10-24T13:45:00Z")
    with open(config.ticker_brief_dir / "collector.log", "a", encoding="utf-8") as handle:
        handle.write("2026-10-24 | us | ZZZ | 1 | 7.0 | written\n")
    assert funnel.write_snapshot(config, "us", DAY).read_bytes() == first
    assert path == config.state_dir / "funnel" / "us" / f"{D}.json"


@pytest.mark.unit
def test_backfill_builds_slots_with_inputs_and_isolates_failures(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    seed_slot(config)
    write_decision(config, ticker="0700.HK", session="cn", date_iso="2026-10-22", plan=BUY_PLAN)
    written, failures = funnel.backfill(config, date(2026, 10, 21), date(2026, 10, 24))
    assert sorted(p.relative_to(config.state_dir).as_posix() for p in written) == [
        "funnel/cn/2026-10-22.json", f"funnel/us/{D}.json",
    ]
    assert failures == []

    real = funnel.write_snapshot

    def flaky(cfg, session, day):
        if session == "cn":
            raise RuntimeError("boom")
        return real(cfg, session, day)

    monkeypatch.setattr(funnel, "write_snapshot", flaky)
    written, failures = funnel.backfill(config, date(2026, 10, 21), date(2026, 10, 24))
    assert [p.name for p in written] == [f"{D}.json"]
    assert failures == ["cn 2026-10-22: boom"]


@pytest.mark.unit
def test_cli_build_and_backfill(tmp_path, monkeypatch, capsys):
    config = make_config(tmp_path)
    seed_slot(config)
    monkeypatch.setattr(funnel, "load_config", lambda: config)
    assert funnel.main(["build", "--session", "us", "--date", D]) == 0
    assert "written:" in capsys.readouterr().out
    assert funnel.main(["backfill", "--since", D, "--until", D, "--session", "us"]) == 0
    assert (config.state_dir / "funnel" / "us" / f"{D}.json").is_file()


@pytest.mark.unit
def test_core_collect_failure_does_not_stop_a_ticker_that_ran(tmp_path):
    """Review 45f1591 finding 1: the stop is the first exclusion after the
    last passed stage — a core ticker analysed despite a failed collection
    is pending, then stops where execution skipped it."""
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    write_decision(config, ticker="BBB", date_iso=D, plan=BUY_PLAN)
    with open(config.ticker_brief_dir / "collector.log", "a", encoding="utf-8") as handle:
        handle.write(f"{D} | us | BBB | 0 | - | failed\n")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "BBB", "collect") == ("info", "failed", "reconstructed")
    bbb = ticker_map(snap)["BBB"]
    assert (bbb["final"], bbb["stop"]) == ("pending", None)

    write_order(config, "BBB", "skip", reason="stale-quote")
    bbb = ticker_map(funnel.build_snapshot(config, "us", DAY))["BBB"]
    assert bbb["final"] == "excluded"
    assert (bbb["stop"]["stage"], bbb["stop"]["code"]) == ("execute", "stale-quote")


@pytest.mark.unit
def test_recorded_core_collect_exclusion_does_not_stop_either(tmp_path):
    """Events P1 wrote before the core rule still yield the right stop."""
    config = make_config(tmp_path)
    seed_slot(config)
    events = FunnelEvents(config.state_dir, "us", DAY, "ticker_collectors")
    events.emit("collect", "AAA", "excluded", "failed", "old core failure")
    aaa = ticker_map(funnel.build_snapshot(config, "us", DAY))["AAA"]
    assert (aaa["final"], aaa["stop"]) == ("order-live", None)


@pytest.mark.unit
def test_manual_runs_do_not_mark_execute_as_run(tmp_path):
    """Review 45f1591 finding 2: a manual run's decision, order rows and
    execute events on the slot day never turn scheduled tickers non-pending."""
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    write_decision(config, ticker="MMM", trigger="manual", date_iso=D, plan=BUY_PLAN)
    write_order(config, "MMM", "submitted", dry_run=True)
    events = FunnelEvents(config.state_dir, "us", DAY, "execution_adapter", clock=on_slot_day)
    events.emit("execute", "MMM", "passed", "submitted", "submitted (dry-run)",
                run_id=f"{D}-us-MMM-brief-1", dry_run=True)
    snap = funnel.build_snapshot(config, "us", DAY)
    assert snap["context"]["execute_ran"] is False
    assert ticker_map(snap)["AAA"]["final"] == "pending"
    assert "MMM" not in ticker_map(snap)


@pytest.mark.unit
def test_manual_attempt_shadowing_the_slot_decision_is_explained(tmp_path):
    """Review f59d3fa finding 1: a same-day manual attempt 2 is the adapter's
    current decision; the snapshot says so instead of 'superseded'/unknown."""
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    write_decision(config, ticker="AAA", n=2, trigger="manual", date_iso=D, plan=BUY_PLAN)
    write_order(config, "AAA", "skip", reason="manual-trigger", attempt=2)
    events = FunnelEvents(config.state_dir, "us", DAY, "execution_adapter", clock=on_slot_day)
    events.emit("execute", "AAA", "info", "superseded", "later attempt",
                run_id=f"{D}-us-AAA-brief-1", arm="brief")
    events.emit("execute", "AAA", "excluded", "manual-trigger", "manual-trigger",
                run_id=f"{D}-us-AAA-brief-2", arm="brief")
    snap = funnel.build_snapshot(config, "us", DAY)
    aaa = ticker_map(snap)["AAA"]
    assert stage(snap, "AAA", "decide") == ("passed", "BUY", "reconstructed")
    assert stage(snap, "AAA", "execute") == ("excluded", "manual-shadowed", "reconstructed")
    assert aaa["final"] == "excluded"
    assert aaa["stages"]["execute"]["details"]["manual_run_id"] == f"{D}-us-AAA-brief-2"


@pytest.mark.unit
def test_later_day_execute_events_do_not_change_an_old_snapshot(tmp_path):
    """Review f59d3fa finding 2: execute events follow the order-row rule."""
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    first = funnel.write_snapshot(config, "us", DAY).read_bytes()
    later = FunnelEvents(config.state_dir, "us", DAY, "execution_adapter",
                         clock=lambda: datetime(2026, 10, 24, 13, 45, tzinfo=timezone.utc))
    later.emit("execute", "AAA", "passed", "submitted", "submitted (live)",
               run_id=f"{D}-us-AAA-brief-1", arm="brief", dry_run=False)
    snap = funnel.build_snapshot(config, "us", DAY)
    assert ticker_map(snap)["AAA"]["final"] == "pending"
    assert snap["context"]["events"] == 0
    # Byte-identical: the events file is hashed by its kept lines only.
    assert funnel.write_snapshot(config, "us", DAY).read_bytes() == first


@pytest.mark.unit
def test_manual_rerun_after_execution_never_hides_the_live_order(tmp_path):
    """Review a22eb2f finding 1: a manual attempt written after the execute
    run shadowed nothing — the slot row's live order stands."""
    config = make_config(tmp_path)
    seed_slot(config)  # AAA brief-1 submitted live at 13:45Z
    events = FunnelEvents(config.state_dir, "us", DAY, "execution_adapter", clock=on_slot_day)
    events.emit("execute", "AAA", "passed", "submitted", "submitted (live)",
                run_id=f"{D}-us-AAA-brief-1", arm="brief", dry_run=False)
    row = write_decision(config, ticker="AAA", n=2, trigger="manual", date_iso=D, plan=BUY_PLAN)
    path = config.ledger_dir / "decisions.jsonl"
    lines = path.read_text().splitlines()
    lines[-1] = json.dumps({**row, "decided_at": f"{D}T15:00:00Z"})  # after execute
    path.write_text("\n".join(lines) + "\n")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "AAA", "execute") == ("passed", "submitted", "recorded")
    assert ticker_map(snap)["AAA"]["final"] == "order-live"
    # Even a manual attempt decided BEFORE execute never hides a live order.
    lines[-1] = json.dumps({**row, "decided_at": f"{D}T12:00:00Z"})
    path.write_text("\n".join(lines) + "\n")
    assert ticker_map(funnel.build_snapshot(config, "us", DAY))["AAA"]["final"] == "order-live"


def append_manual(config, ticker, n, decided_at):
    row = write_decision(config, ticker=ticker, n=n, trigger="manual", date_iso=D, plan=BUY_PLAN)
    path = config.ledger_dir / "decisions.jsonl"
    lines = path.read_text().splitlines()
    lines[-1] = json.dumps({**row, "decided_at": decided_at})
    path.write_text("\n".join(lines) + "\n")


def emit_execute(config, ticker, outcome, code, *, attempt=1, arm="brief", at="13:45:00", **details):
    """One execute event, each from its own submit run."""
    clock = datetime.fromisoformat(f"{D}T{at}+00:00")
    FunnelEvents(config.state_dir, "us", DAY, "execution_adapter", clock=lambda: clock).emit(
        "execute", ticker, outcome, code, code,
        run_id=f"{D}-us-{ticker}-{arm}-{attempt}", arm=arm, **details)


@pytest.mark.unit
@pytest.mark.parametrize("decided, notes, rerun, expected", [
    ("12:00:00", [("CCC", "brief")], False, "manual-shadowed"),
    ("12:00:00", [], False, "stale-quote"),  # manual first, but no evidence it was selected
    ("12:00:00", [("AAA", "brief")], False, "stale-quote"),  # another ticker's
    ("12:00:00", [("CCC", "feeds")], False, "stale-quote"),  # another arm's
    ("15:00:00", [("CCC", "brief")], False, "stale-quote"),  # manual attempt came after the note
    ("12:00:00", [("CCC", "brief")], True, "halt"),  # attempt 1 was executed again afterwards
])
def test_manual_shadowing_needs_the_superseded_event(tmp_path, decided, notes, rerun, expected):
    """Only the adapter's `superseded` event for the exact scheduled run_id
    proves a manual shadow; otherwise the attempt's own last result stands."""
    config = make_config(tmp_path)
    seed_slot(config)  # CCC brief-1: skip stale-quote at 13:45Z
    append_manual(config, "CCC", 2, f"{D}T{decided}Z")
    for ticker, arm in notes:
        emit_execute(config, ticker, "info", "superseded", arm=arm)
    if rerun:
        write_order(config, "CCC", "skip", reason="halt", written_at=f"{D}T14:30:00Z")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "CCC", "execute") == ("excluded", expected, "reconstructed")


@pytest.mark.unit
@pytest.mark.parametrize("recorded", [True, False])
def test_other_tickers_rows_never_shadow_an_earlier_dry_order(tmp_path, recorded):
    """One batch: AAA's dry order, a manual AAA decision, then CCC's row."""
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    write_order(config, "AAA", "submitted", dry_run=True, written_at=f"{D}T13:45:01Z")
    if recorded:
        emit_execute(config, "AAA", "passed", "submitted", at="13:45:01", dry_run=True)
    append_manual(config, "AAA", 2, f"{D}T13:45:05Z")
    write_order(config, "CCC", "skip", reason="stale-quote", written_at=f"{D}T13:45:10Z")
    emit_execute(config, "CCC", "excluded", "stale-quote", at="13:45:10")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert ticker_map(snap)["AAA"]["final"] == "order-dry"
    assert stage(snap, "AAA", "execute") == (
        "passed", "submitted", "recorded" if recorded else "reconstructed")


@pytest.mark.unit
@pytest.mark.parametrize("superseded", [True, False])
@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("later", ["manual", "scheduled"])
def test_a_live_order_stands_over_any_later_attempt(tmp_path, later, recorded, superseded):
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    write_order(config, "AAA", "submitted")
    if recorded:
        emit_execute(config, "AAA", "passed", "submitted", dry_run=False, broker_status="accepted")
    if later == "manual":
        append_manual(config, "AAA", 2, f"{D}T14:00:00Z")
    else:
        write_decision(config, ticker="AAA", n=2, date_iso=D, plan=None, decision="HOLD")
    if superseded:
        emit_execute(config, "AAA", "info", "superseded", at="14:30:00")
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    aaa = ticker_map(snap)["AAA"]
    execute = aaa["stages"]["execute"]
    assert (aaa["final"], aaa["stop"]) == ("order-live", None)
    assert stage(snap, "AAA", "execute") == (
        "passed", "submitted", "recorded" if recorded else "reconstructed")
    assert execute["details"]["run_id"] == f"{D}-us-AAA-brief-1"
    assert execute["details"]["dry_run"] is False
    codes = [e["code"] for e in execute["events"]]
    assert "submitted" in codes
    if superseded:
        assert execute["notes"] == 1 if recorded else "superseded" in codes
    # The partial event is kept as written; the ledger fills the details.
    assert execute["details"]["client_order_id"] == f"{D}-us-AAA-entry"
    assert execute["details"]["qty"] == 10
    if recorded:
        event, ledger = execute["events"]
        assert "qty" not in event["details"] and "client_order_id" not in event["details"]
        assert ledger["details"]["qty"] == 10


@pytest.mark.unit
def test_a_complete_recorded_event_is_left_as_written(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    write_order(config, "AAA", "submitted")
    emit_execute(config, "AAA", "passed", "submitted", dry_run=False, broker_status="accepted",
                 client_order_id=f"{D}-us-AAA-entry", order_kind="bracket", qty=10,
                 limit_price=100.0, stop_price=None)
    execute = ticker_map(funnel.build_snapshot(config, "us", DAY))["AAA"]["stages"]["execute"]
    assert execute["provenance"] == "recorded"
    (event,) = execute["events"]
    assert execute["details"] == event["details"]


@pytest.mark.unit
def test_a_live_order_with_a_lost_event_stands_over_later_recorded_results(tmp_path):
    config = make_config(tmp_path)
    seed_slot(config)  # AAA brief-1 live in the ledger, no event
    for ticker, outcome, code, details in (
        ("AAA", "excluded", "feeds-arm", {"arm": "feeds"}),
        ("AAA", "info", "cancel", {}),
        ("AAA", "excluded", "stale-quote", {"dry_run": False}),
        ("AAA", "passed", "submitted", {"dry_run": True}),
    ):
        emit_execute(config, ticker, outcome, code, at="14:30:00", **details)
        snap = funnel.build_snapshot(config, "us", DAY)
        assert ticker_map(snap)["AAA"]["final"] == "order-live", code
        execute = ticker_map(snap)["AAA"]["stages"]["execute"]
        assert execute["details"]["dry_run"] is False
        assert execute["events"][0]["code"] in (code, "feeds-arm")  # recorded trail kept


@pytest.mark.unit
def test_the_newest_live_order_and_a_newer_dry_order_beat_older_notes(tmp_path):
    config = make_config(tmp_path)
    for ticker in ("AAA", "BBB"):
        write_decision(config, ticker=ticker, date_iso=D, plan=BUY_PLAN)
        write_decision(config, ticker=ticker, n=2, date_iso=D, plan=BUY_PLAN)
        emit_execute(config, ticker, "info", "superseded", at="14:00:00")
    # AAA: attempt 1 live and recorded, attempt 2 live with its event lost.
    write_order(config, "AAA", "submitted")
    emit_execute(config, "AAA", "passed", "submitted", dry_run=False)
    write_order(config, "AAA", "submitted", attempt=2, written_at=f"{D}T14:00:00Z")
    # BBB: attempt 2 dry with its event lost.
    write_order(config, "BBB", "submitted", dry_run=True, attempt=2, written_at=f"{D}T14:00:00Z")
    snap = funnel.build_snapshot(config, "us", DAY)
    for ticker, final in (("AAA", "order-live"), ("BBB", "order-dry")):
        entry = ticker_map(snap)[ticker]
        assert entry["final"] == final
        assert entry["stages"]["execute"]["details"]["run_id"] == f"{D}-us-{ticker}-brief-2"
        assert entry["stages"]["execute"]["provenance"] == "reconstructed"


DRY = {"kind": "submitted", "dry_run": True, "status": None}
STALE = {"kind": "skip", "reason": "stale-quote"}
RISK = {"kind": "skip", "reason": "total-risk"}
REJECTED = {"kind": "submitted", "status": "rejected"}


def emit_for_row(config, row, **fields):
    """The event the adapter writes for an order row given as above."""
    if row["kind"] == "skip":
        emit_execute(config, "AAA", "excluded", row["reason"], dry_run=False, **fields)
    else:
        emit_execute(config, "AAA", "passed", "submitted", dry_run=True, **fields)


def aaa_execute(config):
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    entry = ticker_map(snap)["AAA"]
    return entry["final"], entry["stages"]["execute"]


@pytest.mark.unit
@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("stale_row", [True, False])
@pytest.mark.parametrize("stale, newer, final, code", [
    (STALE, DRY, "order-dry", "submitted"),
    (DRY, RISK, "excluded", "total-risk"),
    (DRY, REJECTED, "excluded", "rejected"),
])
def test_a_newer_ledger_result_beats_a_superseded_attempts_event(
    tmp_path, stale, newer, final, code, stale_row, paired
):
    """Review of 0eea4eb: attempt 2's order row lost its event."""
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    if stale_row:
        write_order(config, "AAA", **stale)
    emit_for_row(config, stale)
    write_decision(config, ticker="AAA", n=2, date_iso=D, plan=BUY_PLAN)
    emit_execute(config, "AAA", "info", "superseded", at="14:00:00")
    write_order(config, "AAA", attempt=2, written_at=f"{D}T14:00:00Z", **newer)
    if paired:  # the same submit run goes on to the feeds arm
        write_decision(config, ticker="AAA", arm="feeds", date_iso=D, plan=None, decision="HOLD")
        emit_execute(config, "AAA", "excluded", "feeds-arm", arm="feeds", at="14:00:05")
    got, execute = aaa_execute(config)
    assert (got, execute["code"], execute["provenance"]) == (final, code, "reconstructed")
    assert execute["details"]["run_id"] == f"{D}-us-AAA-brief-2"
    codes = [e["code"] for e in execute["events"]]
    # The recorded deciding run comes first, then the ledger trail.
    assert codes[0] == ("feeds-arm" if paired else stale.get("reason", "submitted"))
    assert code in codes[1:]


@pytest.mark.unit
@pytest.mark.parametrize("later_hold", [False, True])
@pytest.mark.parametrize("at", ["14:00:00", "13:45:00"])  # later, or a tie in ledger order
@pytest.mark.parametrize("first, second, final, code", [
    (DRY, RISK, "excluded", "total-risk"),
    (STALE, DRY, "order-dry", "submitted"),
])
def test_a_later_ledger_result_of_the_same_run_beats_its_event(
    tmp_path, first, second, final, code, at, later_hold
):
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    write_order(config, "AAA", **first)
    emit_for_row(config, first)
    write_order(config, "AAA", written_at=f"{D}T{at}Z", **second)
    if later_hold:  # attempt 2 left no execute trace
        write_decision(config, ticker="AAA", n=2, date_iso=D, plan=None, decision="HOLD")
    got, execute = aaa_execute(config)
    assert (got, execute["code"], execute["provenance"]) == (final, code, "reconstructed")
    assert execute["details"]["run_id"] == f"{D}-us-AAA-brief-1"
    codes = [e["code"] for e in execute["events"]]
    assert codes[0] == first.get("reason", "submitted")
    assert codes.count(code) == 1


@pytest.mark.unit
@pytest.mark.parametrize("attempt", [1, 2])
@pytest.mark.parametrize("at", ["14:00:00", "13:45:00"])  # newer event, or an undecidable tie
def test_a_ledger_result_not_known_to_be_newer_only_joins_the_trail(tmp_path, attempt, at):
    """The recorded skip's own row is lost, the dry row's event too."""
    config = make_config(tmp_path)
    for n in (1, 2):
        write_decision(config, ticker="AAA", n=n, date_iso=D, plan=BUY_PLAN)
    write_order(config, "AAA", attempt=2, **DRY)
    emit_for_row(config, STALE, attempt=attempt, at=at)
    got, execute = aaa_execute(config)
    assert (got, execute["code"], execute["provenance"]) == ("excluded", "stale-quote", "recorded")
    assert [e["code"] for e in execute["events"]] == ["stale-quote", "submitted"]
    assert execute["events"][1]["details"]["run_id"] == f"{D}-us-AAA-brief-2"


@pytest.mark.unit
@pytest.mark.parametrize("later", ["hold", "intent", "nothing"])
def test_an_attempt_without_a_ledger_result_replaces_nothing(tmp_path, later):
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    write_order(config, "AAA", **DRY)
    emit_for_row(config, DRY)
    if later == "hold":
        write_decision(config, ticker="AAA", n=2, date_iso=D, plan=None, decision="HOLD")
    else:
        write_decision(config, ticker="AAA", n=2, date_iso=D, plan=BUY_PLAN)
    if later == "intent":
        write_order(config, "AAA", "intent", attempt=2, written_at=f"{D}T14:00:00Z")
    got, execute = aaa_execute(config)
    assert (got, execute["provenance"]) == ("order-dry", "recorded")
    assert [e["code"] for e in execute["events"]] == ["submitted"]


@pytest.mark.unit
@pytest.mark.parametrize("row, final, outcome, code", [
    (DRY, "order-dry", "passed", "submitted"), (RISK, "excluded", "excluded", "total-risk"),
])
def test_a_fully_recorded_paired_slot_stays_recorded(tmp_path, row, final, outcome, code):
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    write_decision(config, ticker="AAA", arm="feeds", date_iso=D, plan=None, decision="HOLD")
    write_order(config, "AAA", **row)
    # One submit run writes both; the clock ticked between the row and its event.
    clock = datetime(2026, 10, 23, 13, 45, 1, tzinfo=timezone.utc)
    events = FunnelEvents(config.state_dir, "us", DAY, "execution_adapter", clock=lambda: clock)
    events.emit("execute", "AAA", outcome, code, code, run_id=f"{D}-us-AAA-brief-1",
                arm="brief", dry_run=row.get("dry_run", False))
    events.emit("execute", "AAA", "excluded", "feeds-arm", "feeds-arm",
                run_id=f"{D}-us-AAA-feeds-1", arm="feeds")
    got, execute = aaa_execute(config)
    assert (got, execute["code"], execute["provenance"]) == (final, code, "recorded")
    assert [e["code"] for e in execute["events"]] == [code, "feeds-arm"]


@pytest.mark.unit
@pytest.mark.parametrize("row", [
    {"dry_run": None}, {"dry_run": "false"}, {"dry_run": 0},
    {"status": "rejected"}, {"status": "REJECTED"},
    {"ticker": "ZZZ", "run_id": f"{D}-us-AAA-brief-1"}, {"session": "cn"},
    {"attempt": 9},  # no such decision
    {"attempt": 2},  # the manual attempt's own order
    {"written_at": "2026-10-24T13:45:00Z"},
])
def test_rows_that_are_no_live_order_of_the_slot(tmp_path, row):
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    append_manual(config, "AAA", 2, f"{D}T12:00:00Z")
    write_order(config, **{"ticker": "AAA", "kind": "submitted", **row})
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    assert ticker_map(snap)["AAA"]["final"] not in ("order-live", "order-dry")


@pytest.mark.unit
@pytest.mark.parametrize("event", [
    {}, {"dry_run": "false"}, {"dry_run": False, "broker_status": "rejected"},
    {"dry_run": False, "attempt": 9}, {"dry_run": False, "attempt": 2},
    {"dry_run": True, "attempt": 9}, {"dry_run": True, "broker_status": "rejected"},
])
def test_events_that_are_no_live_order_of_the_slot(tmp_path, event):
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    append_manual(config, "AAA", 2, f"{D}T12:00:00Z")
    emit_execute(config, "AAA", "passed", "submitted", **event)
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    assert ticker_map(snap)["AAA"]["final"] not in ("order-live", "order-dry")


NVDA_ENTRY = f"{SLOT.isoformat()}-us-NVDA-entry"


def nvda_run(n):
    return f"{SLOT.isoformat()}-us-NVDA-brief-{n}"


def crash_then_recover(config, *, origin, recoverer, lost):
    """The real adapter on a fake broker: attempt 1 crashes between its live
    intent and the result, attempt 2 recovers the order; then drop ``lost``."""

    def submit(broker, n, trigger):
        manual = {"run_id": nvda_run(n), "execute": True} if trigger == "manual" else {}
        return submit_slot(config, broker, settings=live_settings(), **manual)

    def crash(spec):
        raise KeyboardInterrupt

    write_decision(config, n=1, trigger=origin)
    crashing = FakeBroker()
    crashing.submit_hook = crash
    with pytest.raises(KeyboardInterrupt):
        submit(crashing, 1, origin)
    write_decision(config, n=2, trigger=recoverer)
    broker = FakeBroker(broker_orders={NVDA_ENTRY: broker_order(NVDA_ENTRY, qty=77)})
    assert submit(broker, 2, recoverer)["recovered"] == 1
    assert broker.submitted == []
    if lost == "event":
        events_path(config.state_dir, "us", SLOT).unlink()
    elif lost == "row":
        path = config.ledger_dir / "orders.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        path.write_text("".join(x for x in lines if "recovered-intent" not in x), encoding="utf-8")


def nvda_snapshot(config):
    path = funnel.write_snapshot(config, "us", SLOT)
    first = path.read_bytes()
    assert funnel.write_snapshot(config, "us", SLOT).read_bytes() == first
    snap = json.loads(first)
    return snap, ticker_map(snap)["NVDA"]


@pytest.mark.unit
@pytest.mark.parametrize("lost", [None, "event", "row"])
@pytest.mark.parametrize("later_hold", [False, True])
def test_a_recovered_manual_order_is_never_a_scheduled_one(tmp_path, lost, later_hold):
    config = make_config(tmp_path)
    crash_then_recover(config, origin="manual", recoverer="core", lost=lost)
    if later_hold:
        write_decision(config, n=3, plan=None, decision="HOLD")
    snap, nvda = nvda_snapshot(config)
    assert snap["counts"]["final"]["order-live"] == 0
    assert nvda["final"] == ("excluded" if later_hold else "unknown")
    execute = nvda["stages"]["execute"]
    assert execute["code"] == ("hold" if later_hold else "recovered-other-order")
    (note,) = [e for e in execute["events"] if e["code"] == "recovered-other-order"]
    assert (note["details"]["run_id"], note["details"]["origin_run_id"]) == (nvda_run(2), nvda_run(1))
    assert "ledger/orders.jsonl#manual-recovery" in snap["context"]["inputs"]


@pytest.mark.unit
@pytest.mark.parametrize("lost", [None, "event", "row"])
@pytest.mark.parametrize("later_hold", [False, True])
@pytest.mark.parametrize("recoverer", ["manual", "core"])
def test_a_recovered_scheduled_order_stays_with_its_attempt(tmp_path, recoverer, later_hold, lost):
    config = make_config(tmp_path)
    crash_then_recover(config, origin="core", recoverer=recoverer, lost=lost)
    if lost == "event" and recoverer == "core":
        # Only the recovery event is lost; the superseded one was written.
        FunnelEvents(config.state_dir, "us", SLOT, "execution_adapter",
                     clock=lambda: datetime(2026, 8, 7, 13, 40, tzinfo=timezone.utc)).emit(
            "execute", "NVDA", "info", "superseded", "x", run_id=nvda_run(1), arm="brief")
    if later_hold:
        write_decision(config, n=3, plan=None, decision="HOLD")
    snap, nvda = nvda_snapshot(config)
    execute = nvda["stages"]["execute"]
    assert (nvda["final"], execute["provenance"]) == ("order-live", "reconstructed")
    details = execute["details"]
    assert (details["run_id"], details["recorded_run_id"]) == (nvda_run(1), nvda_run(2))
    assert (details["client_order_id"], details["qty"]) == (NVDA_ENTRY, 77)
    notes = [e for e in execute["events"] if e["code"] == "recovered-other-order"]
    assert len(notes) == (1 if recoverer == "core" else 0)
    label = (f"funnel/us/{SLOT.isoformat()}.events.jsonl" if lost == "row"
             else "ledger/orders.jsonl") + "#manual-recovery"
    assert (label in snap["context"]["inputs"]) == (recoverer == "manual")


@pytest.mark.unit
def test_an_attempt_recovering_its_own_order_stays_recorded(tmp_path):
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    write_order(config, "AAA", "intent")
    write_order(config, "AAA", "submitted", reason="recovered-intent")
    emit_execute(config, "AAA", "passed", "submitted", dry_run=False,
                 client_order_id=f"{D}-us-AAA-entry")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "AAA", "execute") == ("passed", "submitted", "recorded")
    assert ticker_map(snap)["AAA"]["final"] == "order-live"


@pytest.mark.unit
@pytest.mark.parametrize("intent", [
    None,
    {"attempt": 9},  # no such decision
    {"client_order_id": f"{D}-us-AAA-close-1"},
    {"dry_run": True},
    {"written_at": "2026-10-22T13:45:00Z"},
])
def test_a_recovery_without_a_known_origin_is_nobodys_order(tmp_path, intent):
    config = make_config(tmp_path)
    for ticker in ("AAA", "BBB"):
        write_decision(config, ticker=ticker, date_iso=D, plan=BUY_PLAN)
    if intent is not None:
        write_order(config, "AAA", "intent", **intent)
    write_order(config, "AAA", "submitted", reason="recovered-intent")
    emit_execute(config, "AAA", "passed", "submitted", dry_run=False,
                 client_order_id=f"{D}-us-AAA-entry")
    write_order(config, "BBB", "submitted")  # an unrelated live order
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    assert stage(snap, "AAA", "execute") == ("info", None, "unknown")
    assert ticker_map(snap)["AAA"]["final"] == "unknown"
    assert ticker_map(snap)["BBB"]["final"] == "order-live"


def write_close(config, n, kind="submitted", **fields):
    write_order(config, "AAA", kind, client_order_id=f"{D}-us-AAA-close-{n}", **{
        "order_kind": "close", "tif": "day", "stop_price": None, "target_price": None, **fields})


@pytest.mark.unit
@pytest.mark.parametrize("with_id", [True, False])
def test_a_resubmitted_close_replaces_the_recorded_one(tmp_path, with_id):
    """`run_refresh` places close-2 under close-1's run_id, without an event."""
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=SELL_PLAN)
    write_close(config, 1, qty=50)
    identity = {"client_order_id": f"{D}-us-AAA-close-1"} if with_id else {}
    emit_execute(config, "AAA", "passed", "submitted", dry_run=False, qty=50, **identity)
    assert stage(funnel.build_snapshot(config, "us", DAY), "AAA", "execute")[2] == "recorded"
    write_close(config, 2, qty=20, written_at=f"{D}T20:30:00Z")
    snap = funnel.build_snapshot(config, "us", DAY)
    execute = ticker_map(snap)["AAA"]["stages"]["execute"]
    assert ticker_map(snap)["AAA"]["final"] == "order-live"
    assert execute["provenance"] == "reconstructed"
    assert (execute["details"]["client_order_id"], execute["details"]["qty"]) == (
        f"{D}-us-AAA-close-2", 20)
    assert execute["events"][0]["details"]["qty"] == 50  # the original event is kept


@pytest.mark.unit
@pytest.mark.parametrize("origin", ["manual", "core"])
@pytest.mark.parametrize("evidence", ["row", "event", "event-without-id", "none"])
@pytest.mark.parametrize("refreshed", ["20:30:00", "13:45:00"])  # later, or a tie
def test_a_resubmitted_close_keeps_the_owner_of_the_recovered_one(
    tmp_path, origin, evidence, refreshed
):
    config = make_config(tmp_path)
    recoverer = "core" if origin == "manual" else "manual"
    write_decision(config, ticker="AAA", trigger=origin, date_iso=D, plan=SELL_PLAN)
    write_decision(config, ticker="AAA", n=2, trigger=recoverer, date_iso=D, plan=SELL_PLAN)
    write_close(config, 1, "intent", qty=50)
    if evidence == "row":
        write_close(config, 1, attempt=2, reason="recovered-intent", qty=50)
    elif evidence != "none":
        identity = {"client_order_id": f"{D}-us-AAA-close-1"} if evidence == "event" else {}
        emit_execute(config, "AAA", "passed", "submitted", attempt=2, dry_run=False,
                     order_kind="close", **identity)
    for kind in ("intent", "submitted"):
        write_close(config, 2, kind, attempt=2, qty=20, written_at=f"{D}T{refreshed}Z")
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    aaa = ticker_map(snap)["AAA"]
    if origin == "manual":
        assert snap["counts"]["final"]["order-live"] == 0
        assert stage(snap, "AAA", "execute") == ("info", "recovered-other-order", "reconstructed")
        assert aaa["final"] == "unknown"
        return
    details = aaa["stages"]["execute"]["details"]
    assert aaa["final"] == "order-live"
    assert (details["client_order_id"], details["qty"]) == (f"{D}-us-AAA-close-2", 20)
    assert (details["run_id"], details["recorded_run_id"]) == (
        f"{D}-us-AAA-brief-1", f"{D}-us-AAA-brief-2")


@pytest.mark.unit
@pytest.mark.parametrize("entry_event", [True, False])
@pytest.mark.parametrize("with_id", [True, False])
@pytest.mark.parametrize("at", ["14:30:00", "13:45:00"])  # later, or a tie with the rows
def test_a_later_event_backed_recovery_beats_an_older_ledger_order(
    tmp_path, entry_event, with_id, at
):
    config = make_config(tmp_path)
    for n, plan in enumerate((BUY_PLAN, SELL_PLAN, SELL_PLAN), start=1):
        write_decision(config, ticker="AAA", n=n, date_iso=D, plan=plan)
    write_order(config, "AAA", "submitted")
    if entry_event:
        emit_execute(config, "AAA", "passed", "submitted", dry_run=False, qty=10,
                     client_order_id=f"{D}-us-AAA-entry")
    write_close(config, 1, "intent", attempt=2, qty=7)
    # Partial: the quantity comes from the intent the event is matched to.
    identity = {"client_order_id": f"{D}-us-AAA-close-1"} if with_id else {}
    emit_execute(config, "AAA", "passed", "submitted", attempt=3, at=at, dry_run=False,
                 order_kind="close", **identity)
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "AAA", "execute") == ("passed", "submitted", "reconstructed")
    details = ticker_map(snap)["AAA"]["stages"]["execute"]["details"]
    assert (details["client_order_id"], details["qty"]) == (f"{D}-us-AAA-close-1", 7)
    assert (details["run_id"], details["recorded_run_id"]) == (
        f"{D}-us-AAA-brief-2", f"{D}-us-AAA-brief-3")


@pytest.mark.unit
def test_a_newer_ledger_order_beats_an_older_event_backed_recovery(tmp_path):
    config = make_config(tmp_path)
    for n, plan in enumerate((SELL_PLAN, SELL_PLAN, BUY_PLAN), start=1):
        write_decision(config, ticker="AAA", n=n, date_iso=D, plan=plan)
    write_close(config, 1, "intent", qty=7)
    emit_execute(config, "AAA", "passed", "submitted", attempt=2, at="14:00:00", dry_run=False,
                 client_order_id=f"{D}-us-AAA-close-1")
    write_order(config, "AAA", "submitted", attempt=3, written_at=f"{D}T14:30:00Z")
    details = ticker_map(funnel.build_snapshot(config, "us", DAY))["AAA"]["stages"]["execute"]["details"]
    assert (details["run_id"], details["client_order_id"]) == (
        f"{D}-us-AAA-brief-3", f"{D}-us-AAA-entry")


@pytest.mark.unit
@pytest.mark.parametrize("refreshed", [False, True])
def test_an_own_submission_with_a_lost_row_is_ordered_like_the_ledger(tmp_path, refreshed):
    """It is newer than the entry; a refresh's close-2 is never its order."""
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=BUY_PLAN)
    write_decision(config, ticker="AAA", n=2, date_iso=D, plan=SELL_PLAN)
    write_order(config, "AAA", "submitted")
    write_close(config, 1, "intent", attempt=2, qty=7, written_at=f"{D}T14:00:00Z")
    emit_execute(config, "AAA", "passed", "submitted", attempt=2, at="14:00:00", dry_run=False)
    if refreshed:
        write_close(config, 2, attempt=2, qty=3, written_at=f"{D}T20:30:00Z")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "AAA", "execute") == (
        "passed", "submitted", "reconstructed" if refreshed else "recorded")
    details = ticker_map(snap)["AAA"]["stages"]["execute"]["details"]
    assert details["run_id"] == f"{D}-us-AAA-brief-2"
    assert (details["client_order_id"], details["qty"]) == (
        (f"{D}-us-AAA-close-2", 3) if refreshed else (f"{D}-us-AAA-close-1", 7))


@pytest.mark.unit
@pytest.mark.parametrize("origin", ["manual", "core"])
@pytest.mark.parametrize("identity", [
    {"order_kind": "close"},
    {},  # the SELL decision still says it is a close
    {"order_kind": "bracket"},  # contradicts the SELL decision: nobody's order
])
def test_a_recovery_event_without_an_id_is_never_bound_to_another_order(tmp_path, origin, identity):
    """A close intent, an unrelated entry intent, then the close's recovery."""
    config = make_config(tmp_path)
    other = "core" if origin == "manual" else "manual"
    write_decision(config, ticker="AAA", trigger=origin, date_iso=D, plan=SELL_PLAN)
    write_decision(config, ticker="AAA", n=2, trigger=other, date_iso=D, plan=BUY_PLAN)
    write_decision(config, ticker="AAA", n=3, date_iso=D, plan=SELL_PLAN)
    write_close(config, 1, "intent", qty=7)
    write_order(config, "AAA", "intent", attempt=2, written_at=f"{D}T14:00:00Z")
    emit_execute(config, "AAA", "passed", "submitted", attempt=3, at="14:30:00", dry_run=False,
                 **identity)
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    aaa = ticker_map(snap)["AAA"]
    details = aaa["stages"]["execute"]["details"]
    if identity.get("order_kind") == "bracket":
        assert stage(snap, "AAA", "execute") == ("info", None, "unknown")
        assert (aaa["final"], details["origin_run_id"]) == ("unknown", None)
    elif origin == "manual":
        assert stage(snap, "AAA", "execute") == ("info", "recovered-other-order", "reconstructed")
        assert (aaa["final"], details["origin_run_id"]) == ("unknown", f"{D}-us-AAA-brief-1")
    else:
        assert aaa["final"] == "order-live"
        assert (details["run_id"], details["client_order_id"], details["qty"]) == (
            f"{D}-us-AAA-brief-1", f"{D}-us-AAA-close-1", 7)


@pytest.mark.unit
@pytest.mark.parametrize("mark, exact", [
    ({}, 2), (None, None), ({"other_run": True}, None), ({"arm": "feeds"}, None),
])
def test_a_shadowing_manual_attempt_is_named_only_on_evidence(tmp_path, mark, exact):
    """Attempt 2 was selected; attempt 3 came before the event was written."""
    config = make_config(tmp_path)
    write_decision(config, ticker="CCC", date_iso=D, plan=BUY_PLAN)
    append_manual(config, "CCC", 2, f"{D}T12:00:00Z")
    append_manual(config, "CCC", 3, f"{D}T13:44:59Z")

    def emitter():
        return FunnelEvents(config.state_dir, "us", DAY, "execution_adapter", clock=on_slot_day)

    events = emitter()
    events.emit("execute", "CCC", "info", "superseded", "x", run_id=f"{D}-us-CCC-brief-1", arm="brief")
    if mark is not None:
        (emitter() if mark.get("other_run") else events).emit(
            "execute", "CCC", "excluded", "manual-trigger", "manual-trigger",
            run_id=f"{D}-us-CCC-brief-2", arm=mark.get("arm", "brief"))
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    assert stage(snap, "CCC", "execute") == ("excluded", "manual-shadowed", "reconstructed")
    details = ticker_map(snap)["CCC"]["stages"]["execute"]["details"]
    if exact:
        assert details["manual_run_id"] == f"{D}-us-CCC-brief-{exact}"
        assert "manual_candidates" not in details
    else:
        assert details["manual_run_id"] is None
        assert details["manual_candidates"] == [f"{D}-us-CCC-brief-{n}" for n in (2, 3)]


@pytest.mark.unit
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_cn_submission_event_is_no_order(tmp_path, dry_run):
    config = make_config(tmp_path)
    write_decision(config, ticker="0700.HK", session="cn", date_iso=D, plan=BUY_PLAN)
    FunnelEvents(config.state_dir, "cn", DAY, "execution_adapter", clock=on_slot_day).emit(
        "execute", "0700.HK", "passed", "submitted", "x",
        run_id=f"{D}-cn-0700.HK-brief-1", arm="brief", dry_run=dry_run)
    snap = funnel.build_snapshot(config, "cn", DAY)
    assert snap["context"]["events"] == 1
    assert stage(snap, "0700.HK", "execute") == ("excluded", "non-us-session", "reconstructed")
    assert ticker_map(snap)["0700.HK"]["final"] == "excluded"


@pytest.mark.unit
@pytest.mark.parametrize("outcome, code, details", [
    ("info", "superseded", {}),
    ("passed", "submitted", {"dry_run": False}),
    ("passed", "submitted", {"dry_run": True}),
])
def test_an_event_of_another_arm_proves_nothing(tmp_path, outcome, code, details):
    config = make_config(tmp_path)
    seed_slot(config)  # CCC brief-1: skip stale-quote
    append_manual(config, "CCC", 2, f"{D}T12:00:00Z")
    FunnelEvents(config.state_dir, "us", DAY, "execution_adapter", clock=on_slot_day).emit(
        "execute", "CCC", outcome, code, "x", run_id=f"{D}-us-CCC-brief-1", arm="feeds", **details)
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "CCC", "execute") == ("excluded", "stale-quote", "reconstructed")


@pytest.mark.unit
def test_no_usable_pool_falls_back_to_core_yaml(tmp_path):
    """Review 887c5a8 finding 2: as the components do, a slot without a
    usable pool reads core.<session>.yaml; a too-old pool's opportunity
    layer is reconstructed as dropped."""
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    pool = config.pool_dir / "us" / f"{D}.json"
    stale = json.loads(pool.read_text())
    stale["as_of_date"] = "2026-10-01"  # gap > the 3-day cap ⇒ absent
    pool.unlink()
    write_json(config.pool_dir / "us" / "2026-10-01.json", stale)
    (config.pool_dir / "core.us.yaml").write_text(
        "- ticker: AAA\n- ticker: BBB\n", encoding="utf-8"
    )
    # Without a usable pool only core is collected.
    (config.ticker_brief_dir / "collector.log").write_text(
        f"{D} | us | AAA | 9 | 6.0 | written\n", encoding="utf-8"
    )
    snap = funnel.build_snapshot(config, "us", DAY)
    tickers = ticker_map(snap)
    assert (tickers["AAA"]["layer"], tickers["BBB"]["layer"]) == ("core", "core")
    assert stage(snap, "BBB", "evaluate") == ("info", "skipped-absent", "reconstructed")
    assert stage(snap, "BBB", "trigger") == ("info", None, "unknown")
    assert stage(snap, "CCC", "collect") == (
        "excluded", "opportunity-dropped-stale-pool", "reconstructed",
    )
    assert snap["context"]["pool"]["core_fallback"] is True
    assert "pools/core.us.yaml" in snap["context"]["inputs"]


@pytest.mark.unit
def test_warn_stale_pool_serves_layers_and_watch(tmp_path):
    """Review dafcbf1 finding 1: a pool within the staleness cap but not of
    the slot day still gives layers and the uncollected watch members."""
    config = make_config(tmp_path)
    seed_slot(config, orders=False)
    pool = config.pool_dir / "us" / f"{D}.json"
    data = json.loads(pool.read_text())
    data["as_of_date"] = "2026-10-21"  # gap 2 ≤ cap 3 ⇒ warn
    pool.unlink()
    write_json(config.pool_dir / "us" / "2026-10-21.json", data)
    snap = funnel.build_snapshot(config, "us", DAY)
    tickers = ticker_map(snap)
    assert (tickers["AAA"]["layer"], tickers["CCC"]["layer"]) == ("core", "opportunity")
    assert stage(snap, "EEE", "collect") == ("excluded", "not-collected-watch", "reconstructed")
    assert stage(snap, "AAA", "pool") is None  # no pool was built on the slot day
    assert snap["context"]["pool"]["as_of_date"] == "2026-10-21"
    assert snap["context"]["pool"]["carried_forward"] is False


@pytest.mark.unit
def test_manual_rows_are_a_declared_input(tmp_path):
    """Review dafcbf1 finding 2: manual rows can change the execute stage, so
    they are hashed (under #manual)."""
    config = make_config(tmp_path)
    seed_slot(config)
    emit_execute(config, "CCC", "info", "superseded")
    before = funnel.build_snapshot(config, "us", DAY)
    append_manual(config, "CCC", 2, f"{D}T12:00:00Z")
    after = funnel.build_snapshot(config, "us", DAY)
    assert stage(after, "CCC", "execute") != stage(before, "CCC", "execute")
    assert "ledger/decisions.jsonl#manual" not in before["context"]["inputs"]
    assert "ledger/decisions.jsonl#manual" in after["context"]["inputs"]


@pytest.mark.unit
def test_feeds_only_buy_is_not_pending(tmp_path):
    """Review dafcbf1 finding 3: brief HOLD + feeds BUY passes decide but can
    never execute — excluded by the shape filter even before execute runs."""
    config = make_config(tmp_path)
    write_decision(config, ticker="AAA", date_iso=D, plan=None, decision="HOLD")
    write_decision(config, ticker="AAA", arm="feeds", date_iso=D, plan=BUY_PLAN)
    snap = funnel.build_snapshot(config, "us", DAY)
    aaa = ticker_map(snap)["AAA"]
    assert snap["context"]["execute_ran"] is False
    assert stage(snap, "AAA", "decide")[0] == "passed"
    assert stage(snap, "AAA", "execute") == ("excluded", "hold", "reconstructed")
    assert aaa["final"] == "excluded"


@pytest.mark.unit
def test_snapshot_contract_is_strict_for_writers_lenient_for_readers(tmp_path):
    """Review 3a34391 finding 1 (specs/README.md rule 5)."""
    from pydantic import ValidationError

    from pipeline.contracts.funnel import FunnelSnapshot

    config = make_config(tmp_path)
    seed_slot(config)
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    FunnelSnapshot.model_validate(snap)
    with pytest.raises(ValidationError):
        FunnelSnapshot.model_validate({**snap, "surprise": 1})
    assert FunnelSnapshot.parse_lenient({**snap, "surprise": 1}).session == "us"
    # An unknown stage must carry no code, and a code needs a known stage.
    bad = json.loads(json.dumps(snap))
    bad["tickers"][0]["stages"]["nominate"]["provenance"] = "unknown"
    with pytest.raises(ValidationError):
        FunnelSnapshot.model_validate(bad)


@pytest.mark.unit
def test_invalid_snapshot_is_never_written(tmp_path, monkeypatch):
    from pydantic import ValidationError

    config = make_config(tmp_path)
    seed_slot(config)
    real = funnel.build_snapshot
    monkeypatch.setattr(funnel, "build_snapshot", lambda *a: {**real(*a), "surprise": 1})
    with pytest.raises(ValidationError):
        funnel.write_snapshot(config, "us", DAY)
    assert not (config.state_dir / "funnel" / "us" / f"{D}.json").exists()


@pytest.mark.unit
def test_collector_rerun_skip_reads_exists(tmp_path):
    """Review 3a34391 finding 2: a rerun's 'skipped' row (brief on disk)."""
    config = make_config(tmp_path)
    seed_slot(config)
    with open(config.ticker_brief_dir / "collector.log", "a", encoding="utf-8") as handle:
        handle.write(f"{D} | us | AAA | - | - | skipped\n")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "AAA", "collect") == ("passed", "exists", "reconstructed")


@pytest.mark.unit
def test_refresh_rows_do_not_count_as_an_execute_run(tmp_path):
    """Review 3a34391 finding 3: a refresh neither shadows a decision nor
    counts as a later execution of a shadowed one."""
    config = make_config(tmp_path)
    seed_slot(config)  # CCC skip stale-quote at 13:45Z
    append_manual(config, "CCC", 2, f"{D}T12:00:00Z")
    write_order(config, "CCC", "refresh", written_at=f"{D}T16:00:00Z")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "CCC", "execute") == ("excluded", "stale-quote", "reconstructed")
    emit_execute(config, "CCC", "info", "superseded")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "CCC", "execute") == ("excluded", "manual-shadowed", "reconstructed")


@pytest.mark.unit
@pytest.mark.parametrize("source", ["row", "event"])
def test_manual_trigger_skip_alone_makes_execute_uncertain(tmp_path, source):
    """Reviews 31b5132 / 967d973: a manual run's manual-trigger skip is
    written by the scheduled submit AND by an operator's `submit --run-id`
    without --execute — indistinguishable, so alone it proves nothing: the
    shadowed ticker is unknown (never pending, never manual-shadowed), and
    the evidence is a declared input."""
    config = make_config(tmp_path)
    write_decision(config, ticker="CCC", trigger="catalyst", date_iso=D, plan=BUY_PLAN)
    append_manual(config, "CCC", 2, f"{D}T12:00:00Z")
    without = funnel.build_snapshot(config, "us", DAY)
    assert ticker_map(without)["CCC"]["final"] == "pending"
    if source == "row":
        write_order(config, "CCC", "skip", reason="manual-trigger", attempt=2)
    else:
        events = FunnelEvents(config.state_dir, "us", DAY, "execution_adapter", clock=on_slot_day)
        events.emit("execute", "CCC", "excluded", "manual-trigger", "manual-trigger",
                    run_id=f"{D}-us-CCC-brief-2", arm="brief")
    snap = funnel.build_snapshot(config, "us", DAY)
    context = snap["context"]
    assert (context["execute_ran"], context["execute_uncertain"]) == (False, True)
    assert stage(snap, "CCC", "execute") is None
    assert ticker_map(snap)["CCC"]["final"] == "unknown"
    assert context["inputs"] != without["context"]["inputs"]


@pytest.mark.unit
def test_a_macro_fail_skip_shows_as_its_own_evaluate_code(tmp_path):
    """specs/llm-cost.md R13: the batch's ``macro-eval-fail`` events decide the
    evaluate stage (recorded), not the reconstruction's 'no eval on disk'."""
    config = make_config(tmp_path)
    seed_slot(config)
    write_brief(config, "DDD", 8.0)  # in scope now, never evaluated
    events = FunnelEvents(config.state_dir, "us", DAY, "ticker_evaluators")
    events.emit("evaluate", "DDD", "info", "macro-eval-fail",
                "not evaluated — macro eval fail, step 6 runs it feeds-only")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "DDD", "evaluate") == ("info", "macro-eval-fail", "recorded")


SKIPPED = ("excluded", "skipped-below-threshold", "reconstructed")
UNEXPLAINED = ("info", None, "unknown")


def seed_low_scorers(config):
    """Opportunity ORCL and LOWX, both with a score-4 brief and no eval."""
    write_json(config.pool_dir / "us" / f"{D}.json", {
        "as_of_date": D, "session": "us", "generated_at": f"{D}T09:30:00Z",
        "generator": "test", "carried_forward": False, "core": [{"ticker": "AAA"}],
        "opportunity": [member("ORCL", 7.0, "2026-10-20"), member("LOWX", 7.0, "2026-10-20")],
        "watch": [], "removed": [],
    })
    write_brief(config, "ORCL", 4.0)
    write_brief(config, "LOWX", 4.0)


def orcl_decision(config, arm="brief", decision="HOLD", trigger="catalyst"):
    write_decision(config, ticker="ORCL", trigger=trigger, arm=arm, decision=decision,
                   date_iso=D, plan=None, plan_valid=decision != "ERROR", ticker_v="missing")


@pytest.mark.unit
@pytest.mark.parametrize("arm, decision", [("brief", "HOLD"), ("brief", "ERROR"), ("feeds", "HOLD")])
def test_a_low_score_does_not_explain_a_followed_up_ticker_without_an_eval(tmp_path, arm, decision):
    """Finding F1 on 1f39e99: a catalyst decision below the trigger is a
    post-catalyst follow-up, so a lost eval is unknown — never a skip."""
    config = make_config(tmp_path)
    seed_low_scorers(config)
    assert stage(funnel.build_snapshot(config, "us", DAY), "ORCL", "evaluate") == SKIPPED
    orcl_decision(config, arm, decision)
    snap = json.loads(funnel.write_snapshot(config, "us", DAY).read_text(encoding="utf-8"))
    assert stage(snap, "ORCL", "evaluate") == UNEXPLAINED
    assert stage(snap, "ORCL", "trigger") == ("passed", "catalyst", "reconstructed")
    assert ticker_map(snap)["ORCL"]["stop"]["stage"] == "decide"
    assert stage(snap, "LOWX", "evaluate") == SKIPPED  # no follow-up evidence


@pytest.mark.unit
@pytest.mark.parametrize("event, details, expected", [
    (("trigger", "passed", "catalyst"), {"flags": ["post-catalyst"]}, UNEXPLAINED),
    (("trigger", "passed", "macro-fail-feeds-only"), {"flags": ["macro-fail", "post-catalyst"]}, UNEXPLAINED),
    (("trigger", "excluded", "budget-dropped"), {"score": 4.0}, UNEXPLAINED),
    (("decide", "excluded", "ERROR"), {"flags": ["post-catalyst"]}, UNEXPLAINED),
    (("decide", "excluded", "ERROR"), {"flags": None}, SKIPPED),
    (("trigger", "excluded", "below-threshold"), {"score": 4.0, "threshold": 7.0}, SKIPPED),
])
def test_follow_up_evidence_from_events_alone(tmp_path, event, details, expected):
    config = make_config(tmp_path)
    seed_low_scorers(config)
    name, outcome, code = event
    FunnelEvents(config.state_dir, "us", DAY, "analysis_runner").emit(
        name, "ORCL", outcome, code, "x", **details)
    snap = funnel.build_snapshot(config, "us", DAY)
    assert snap["context"]["events"] == 1
    assert stage(snap, "ORCL", "evaluate") == expected
    assert stage(snap, "LOWX", "evaluate") == SKIPPED


@pytest.mark.unit
def test_superseded_trigger_events_and_manual_rows_are_no_follow_up_evidence(tmp_path):
    config = make_config(tmp_path)
    seed_low_scorers(config)
    for outcome, code, flags in (("passed", "catalyst", ["post-catalyst"]),
                                 ("excluded", "below-threshold", [])):
        FunnelEvents(config.state_dir, "us", DAY, "analysis_runner").emit(
            "trigger", "ORCL", outcome, code, "x", flags=flags)
    orcl_decision(config, trigger="manual")
    assert stage(funnel.build_snapshot(config, "us", DAY), "ORCL", "evaluate") == SKIPPED


@pytest.mark.unit
@pytest.mark.parametrize("outcome, code", [
    ("passed", "pass"), ("excluded", "fail"), ("info", "eval-error"),
    ("info", "macro-eval-fail"), ("excluded", "skipped-below-threshold"),
])
def test_recorded_evaluate_events_decide_a_follow_up_too(tmp_path, outcome, code):
    config = make_config(tmp_path)
    seed_low_scorers(config)
    orcl_decision(config)
    FunnelEvents(config.state_dir, "us", DAY, "ticker_evaluators").emit(
        "evaluate", "ORCL", outcome, code, "x")
    snap = funnel.build_snapshot(config, "us", DAY)
    assert stage(snap, "ORCL", "evaluate") == (outcome, code, "recorded")


@pytest.mark.unit
def test_files_that_explain_a_follow_up_still_win(tmp_path):
    """A revision-bound verdict or an absent brief is the answer; an eval of
    another revision is not."""
    config = make_config(tmp_path)
    seed_low_scorers(config)
    orcl_decision(config)

    def evaluated():
        return stage(funnel.build_snapshot(config, "us", DAY), "ORCL", "evaluate")

    write_brief(config, "ORCL", 4.0, "warn")
    assert evaluated() == ("passed", "warn", "reconstructed")
    write_brief(config, "ORCL", 4.0, "fail")
    assert evaluated() == ("excluded", "fail", "reconstructed")
    write_brief(config, "ORCL", 4.0, "pass", tamper=True)
    assert evaluated() == UNEXPLAINED
    (config.ticker_brief_dir / "ORCL" / f"{D}.md").unlink()
    assert evaluated() == ("excluded", "skipped-absent", "reconstructed")

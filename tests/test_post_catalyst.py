"""specs/analysis-runner.md "Trigger rules" — the post-catalyst follow-up.

PANW (2026-11-20), DELL (11-27) and AVGO (12-11) fell below the trigger the
session after their earnings and then moved +29%, +20% and +8.7% without an
analysis. An opportunity name the slot analysed for its catalyst now keeps a
brief-arm run for ``post_catalyst_sessions`` sessions after the window ends.
"""
from __future__ import annotations

import json
from datetime import date

import pytest

from pipeline import analysis_runner as ar
from tests.test_analysis_runner import (
    SLOT,
    FakeChild,
    make_config,
    make_resolvers,
    read_records,
    run,
    write_eval,
    write_pool,
)

ON = ar.RunnerSettings(ab_pairing="paired", post_catalyst_sessions=3)


def _brief(path, *, score, window):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(["---", "generated_at: 2026-08-07T04:00:00Z", f"catalyst_score: {score}",
                   "catalyst_type: earnings", f"catalyst_window: {window}", "---", "", "# Brief", "", "Body."])
        + "\n",
        encoding="utf-8",
    )
    return path


def _row(day, ticker, trigger="catalyst", session="us"):
    ref = {"path": "x", "generated_at": f"{day}T04:00:00Z", "sha256": "aa"}
    return {
        "run_id": f"{day}-{session}-{ticker}-brief-1", "pair_id": None, "date": day, "session": session,
        "ticker": ticker, "arm": "brief", "preset": "p", "trigger": trigger, "catalyst_score": 8.0,
        "macro_eval_verdict": "pass", "ticker_eval_verdict": "pass",
        "inputs": {"macro_brief": ref, "ticker_brief": ref, "pool": ref, "config_digest": "d"},
        "decided_at": f"{day}T13:00:00Z", "decision": "HOLD", "plan_valid": False,
    }


def _info(window_end, *, brief_date=SLOT, score=4.0):
    return ar.BriefInfo("pass", None, score, None, brief_date, window_end)


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(("value", "end"), [
    (date(2026, 8, 5), date(2026, 8, 5)),
    ("2026-08-05..2026-08-06", date(2026, 8, 6)),
    ("2026-08-06", date(2026, 8, 6)),
    ("none", None),
    ("next quarter", None),
    (None, None),
])
def test_the_catalyst_window_end_is_read_from_a_date_or_a_range(value, end):
    assert ar.catalyst_window_end(value) == end


@pytest.mark.unit
@pytest.mark.parametrize(("window_end", "due"), [
    (date(2026, 8, 6), (1, date(2026, 8, 6))),  # Thu window, Fri slot: session 1
    (date(2026, 8, 4), (3, date(2026, 8, 4))),  # session 3: the last one
    (date(2026, 8, 3), None),                   # session 4: over
    (date(2026, 8, 7), None),                   # ends today: the catalyst run's own business
    (date(2026, 8, 10), None),                  # still ahead
    (None, None),
])
def test_a_follow_up_is_due_for_k_sessions_after_the_window(window_end, due):
    rows = [_row("2026-08-04", "AVGO")]
    got = ar.post_catalyst_due("AVGO", _info(window_end), session="us", slot_date=SLOT,
                               settings=ON, decision_rows=rows)
    assert got == due


@pytest.mark.unit
@pytest.mark.parametrize(("slot", "due"), [
    (date(2026, 11, 27), 1),  # Thanksgiving has no us slot
    (date(2026, 11, 30), 2),
    (date(2026, 12, 1), 3),
    (date(2026, 12, 2), None),
])
def test_a_nyse_holiday_does_not_use_up_a_follow_up_session(slot, due):
    end = date(2026, 11, 25)
    got = ar.post_catalyst_due("AVGO", _info(end, brief_date=slot), session="us", slot_date=slot,
                               settings=ON, decision_rows=[_row("2026-11-24", "AVGO")])
    assert got == (None if due is None else (due, end))


@pytest.mark.unit
@pytest.mark.parametrize(("ticker", "slot", "due"), [
    # The mainland closed on 2027-02-05 and reopened on the 15th. Hong Kong traded on the 5th and from the 10th on.
    ("688981.SS", date(2027, 2, 15), 1),
    ("688981.SS", date(2027, 2, 17), 3),
    ("688981.SS", date(2027, 2, 18), None),
    ("0981.HK", date(2027, 2, 10), 2),
    ("0981.HK", date(2027, 2, 15), None),
])
def test_a_follow_up_counts_the_days_its_exchange_trades(ticker, slot, due):
    end = date(2027, 2, 4)
    got = ar.post_catalyst_due(ticker, _info(end, brief_date=slot), session="cn", slot_date=slot, settings=ON,
                               decision_rows=[_row("2027-02-04", ticker, session="cn")])
    assert got == (None if due is None else (due, end))


@pytest.mark.unit
def test_a_follow_up_needs_the_rule_on_todays_brief_and_an_earlier_catalyst_run():
    end = date(2026, 8, 6)
    rows = [_row("2026-08-05", "AVGO")]
    off = ar.RunnerSettings(post_catalyst_sessions=0)
    assert ar.post_catalyst_due("AVGO", _info(end), session="us", slot_date=SLOT,
                                settings=off, decision_rows=rows) is None
    # an earlier day's brief served for today
    assert ar.post_catalyst_due("AVGO", _info(end, brief_date=date(2026, 8, 6)), session="us",
                                slot_date=SLOT, settings=ON, decision_rows=rows) is None
    for other in ([_row("2026-08-05", "AVGO", trigger="core")],       # not a catalyst run
                  [_row("2026-08-05", "AVGO", trigger="manual")],
                  [_row("2026-08-05", "AVGO", session="cn")],         # another session
                  [_row("2026-07-20", "AVGO")],                       # beyond the look-back
                  [_row("2026-08-07", "AVGO")],                       # today's own row
                  [_row("2026-08-05", "DELL")]):
        assert ar.post_catalyst_due("AVGO", _info(end), session="us", slot_date=SLOT,
                                    settings=ON, decision_rows=other) is None


@pytest.mark.unit
def test_the_setting_reads_from_env_and_rejects_negatives():
    assert ar.load_settings({ar.POST_CATALYST_SESSIONS_ENV: "3"}).post_catalyst_sessions == 3
    assert ar.load_settings({}).post_catalyst_sessions == 0
    with pytest.raises(ValueError):
        ar.load_settings({ar.POST_CATALYST_SESSIONS_ENV: "-1"})


@pytest.mark.unit
def test_the_config_snapshot_names_the_follow_up_only_when_on(tmp_path):
    analysis = {"llm": "x"}
    off = ar.write_config_digest(tmp_path / "a", ar.RunnerSettings(), analysis)
    same = ar.write_config_digest(tmp_path / "b", ar.RunnerSettings(post_catalyst_sessions=0), analysis)
    on = ar.write_config_digest(tmp_path / "c", ON, analysis)
    assert off == same != on
    snapshot = json.loads((tmp_path / "c" / ar.CONFIG_SNAPSHOT_DIR / f"{on}.json").read_text())
    assert snapshot["post_catalyst_sessions"] == 3


# ---------------------------------------------------------------------------
# In a slot
# ---------------------------------------------------------------------------


def _slot(tmp_path, *, settings, ledger=(), score=4.0, window="2026-08-05..2026-08-06"):
    config = make_config(tmp_path)
    write_pool(config, "us", SLOT, opportunity=(("AVGO", 6.0), ("HOT", 8.0)))
    macro = config.macro_brief_dir / "2026-08-07.us.md"
    _brief(macro, score=0, window="none")
    write_eval(macro, "pass")
    avgo = _brief(config.ticker_brief_dir / "AVGO" / "2026-08-07.md", score=score, window=window)
    write_eval(avgo, "pass")
    hot = _brief(config.ticker_brief_dir / "HOT" / "2026-08-07.md", score=8.0, window="2026-08-10")
    write_eval(hot, "pass")
    config.ledger_dir.mkdir(parents=True, exist_ok=True)
    (config.ledger_dir / ar.DECISIONS_NAME).write_text(
        "".join(json.dumps(r) + "\n" for r in ledger), encoding="utf-8")
    child = FakeChild()
    outcome, emitted = run(config, make_resolvers(macro, {"AVGO": avgo, "HOT": hot}), child, settings=settings)
    return config, child, emitted


@pytest.mark.unit
def test_a_followed_name_below_the_trigger_gets_one_brief_arm_run(tmp_path):
    config, child, emitted = _slot(tmp_path, settings=ON, ledger=[_row("2026-08-05", "AVGO")])
    avgo = [s for s in child.specs if s.ticker == "AVGO"]
    hot = [s for s in child.specs if s.ticker == "HOT"]
    assert [s.arm for s in avgo] == ["brief"]          # never paired
    assert sorted(s.arm for s in hot) == ["brief", "feeds"]  # a real catalyst still pairs
    rows = [r for r in read_records(config) if r.ticker == "AVGO" and r.date == SLOT]
    assert [(r.trigger, r.arm, r.catalyst_score) for r in rows] == [("catalyst", "brief", 4.0)]
    lines = [e for e in emitted if isinstance(e, dict) and e.get("ticker") == "AVGO"]
    assert lines and all("post-catalyst" in (e.get("flags") or []) for e in lines)


@pytest.mark.unit
def test_with_the_follow_up_off_or_no_earlier_run_the_name_stays_below_threshold(tmp_path):
    for settings, ledger in ((ar.RunnerSettings(ab_pairing="paired"), [_row("2026-08-05", "AVGO")]),
                             (ON, [])):
        _config, child, _emitted = _slot(tmp_path / str(len(ledger)) / str(settings.post_catalyst_sessions),
                                         settings=settings, ledger=ledger)
        assert not [s for s in child.specs if s.ticker == "AVGO"]


@pytest.mark.unit
def test_the_funnel_names_the_follow_up(tmp_path):
    config, _child, _emitted = _slot(tmp_path, settings=ON, ledger=[_row("2026-08-05", "AVGO")])
    events = [json.loads(line) for line in
              (config.state_dir / "funnel" / "us" / "2026-08-07.events.jsonl").read_text().splitlines()]
    trigger = [e for e in events if e["ticker"] == "AVGO" and e["stage"] == "trigger"]
    assert [(e["outcome"], e["code"]) for e in trigger] == [("passed", "catalyst")]
    assert trigger[0]["reason"].startswith("post-catalyst follow-up")
    assert "post-catalyst" in trigger[0]["details"]["flags"]


# ---------------------------------------------------------------------------
# Research digest
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_the_digest_marks_a_follow_up():
    from pipeline import research_digest as rd

    stage = {"code": "catalyst", "outcome": "passed",
             "details": {"arms": ["brief"], "flags": ["post-catalyst"], "score": 4.0}}
    brief = "---\ncatalyst_score: 4.0\ncatalyst_type: earnings\ncatalyst_window: 2026-12-09..2026-12-10\n---\nBody\n"
    followed = rd._Ticker("AVGO", {"trigger": stage}, brief, date(2026, 12, 11))
    assert "（事件后跟踪）" in followed.head()
    plain = rd._Ticker("AVGO", {"trigger": {**stage, "details": {"flags": []}}}, brief, date(2026, 12, 11))
    assert "事件后跟踪" not in plain.head()


# ---------------------------------------------------------------------------
# Review F1 (2026-12-15): a brief written after the event may name the next
# event or "none"; the window then comes from the brief the earlier catalyst
# run served.
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("today_end", [None, date(2026, 11, 18)])  # "none" / the next event
def test_the_window_can_come_from_the_brief_an_earlier_run_served(today_end):
    rows = [_row("2026-08-05", "AVGO"), _row("2026-08-06", "AVGO")]
    recorded = {"2026-08-05": date(2026, 8, 6), "2026-08-06": None}
    due = ar.post_catalyst_due("AVGO", _info(today_end), session="us", slot_date=SLOT, settings=ON,
                               decision_rows=rows, window_end_of=lambda row: recorded[row["date"]])
    assert due == (1, date(2026, 8, 6))
    # without the earlier briefs' windows there is nothing to follow
    assert ar.post_catalyst_due("AVGO", _info(today_end), session="us", slot_date=SLOT, settings=ON,
                                decision_rows=rows) is None


@pytest.mark.unit
def test_an_unreadable_earlier_window_is_no_evidence():
    def boom(row):
        raise OSError("gone")

    assert ar.post_catalyst_due("AVGO", _info(None), session="us", slot_date=SLOT, settings=ON,
                                decision_rows=[_row("2026-08-05", "AVGO")], window_end_of=boom) is None


@pytest.mark.unit
def test_the_recorded_window_is_read_from_the_brief_dir_only(tmp_path):
    _brief(tmp_path / "AVGO" / "2026-08-05.md", score=9.0, window="2026-08-05..2026-08-06")
    row = _row("2026-08-05", "AVGO")
    row["inputs"]["ticker_brief"]["path"] = "AVGO/2026-08-05.md"
    assert ar.recorded_window_end(tmp_path, row) == date(2026, 8, 6)
    for path in ("../AVGO/2026-08-05.md", "/etc/passwd", "AVGO/x/2026-08-05.md", "", None):
        row["inputs"]["ticker_brief"]["path"] = path
        assert ar.recorded_window_end(tmp_path, row) is None
    row["inputs"]["ticker_brief"] = None
    assert ar.recorded_window_end(tmp_path, row) is None


@pytest.mark.unit
def test_a_slot_follows_up_when_todays_brief_names_the_next_event(tmp_path):
    earlier = _row("2026-08-05", "AVGO")
    earlier["inputs"]["ticker_brief"]["path"] = "AVGO/2026-08-05.md"
    config = make_config(tmp_path)
    _brief(config.ticker_brief_dir / "AVGO" / "2026-08-05.md", score=9.0, window="2026-08-05..2026-08-06")
    config2, child, _emitted = _slot(tmp_path, settings=ON, ledger=[earlier], window="2026-11-18")
    assert [s.arm for s in child.specs if s.ticker == "AVGO"] == ["brief"]

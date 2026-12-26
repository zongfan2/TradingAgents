"""webui pipeline pages (specs/webui-pages.md): endpoints, write actions, bind.

Fully offline: every endpoint renders from fixture files under a tmp state
dir (TRADINGAGENTS_STATE_DIR) and the manual-trigger subprocess is faked.
Covers R1 (missing files render "not yet run", never a 500), the staleness
rule, carried-forward and verdict badges' data, the halt toggle round-trip
and its visibility from every page, the manual trigger argv, and the R4
localhost-only bind.
"""

import hashlib
import importlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest


@pytest.fixture
def psrv(tmp_path, monkeypatch):
    """webui.server with the whole pipeline state dir redirected to tmp_path."""
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(state))
    # The dirs derive from state_dir; slot times must be the 08:30 defaults.
    for var in (
        "TRADINGAGENTS_MACRO_BRIEF_DIR", "TRADINGAGENTS_TICKER_BRIEF_DIR",
        "TRADINGAGENTS_POOL_DIR", "TRADINGAGENTS_LEDGER_DIR",
        "TRADINGAGENTS_SLOT_TIME_CN", "TRADINGAGENTS_SLOT_TIME_US",
        "TRADINGAGENTS_PIPELINE_PYTHON",
    ):
        monkeypatch.delenv(var, raising=False)
    import webui.server as server

    importlib.reload(server)
    monkeypatch.setattr(server, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(server, "SETTINGS_PATH", tmp_path / "settings.json")
    server._state_dir_for_tests = state  # convenience handle
    return server


def _clock(psrv, monkeypatch, iso_utc):
    moment = datetime.fromisoformat(iso_utc).replace(tzinfo=timezone.utc)
    monkeypatch.setattr(psrv, "_now_utc", lambda: moment)


# ---------------------------------------------------------------------------
# R1 — every page tolerates the pre-first-run state (no files at all)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_all_pages_render_with_no_files(psrv, monkeypatch):
    _clock(psrv, monkeypatch, "2026-08-08T14:00:00")  # Saturday — no staleness
    status = psrv.get_pipeline_status()
    assert status["sessions"]["us"]["present"] is False
    assert status["sessions"]["cn"]["present"] is False
    assert status["halted"] is False

    pool = psrv.get_pipeline_pool("us")
    assert pool["present"] is False and pool["message"] == "not yet run"

    briefs = psrv.list_pipeline_briefs()
    assert briefs["macro"] == [] and briefs["ticker"] == []

    ab = psrv.get_pipeline_ab()
    assert ab["present"] is False and ab["pair_count"] == 0

    decisions = psrv.get_pipeline_decisions()
    assert decisions["present"] is False and decisions["rows"] == []


# ---------------------------------------------------------------------------
# Page 1 — status banner + staleness rule
# ---------------------------------------------------------------------------


def _write_status(psrv, session, data):
    path = psrv._state_dir_for_tests / f"pipeline_status.{session}.json"
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.unit
def test_staleness_red_when_no_slot_by_deadline(psrv, monkeypatch):
    # 2026-08-05 02:00 UTC: cn-local Wed 10:00 (> 08:30+1h) with no status
    # file at all; us-local Tue 22:00 (Aug 4, also past its deadline).
    _clock(psrv, monkeypatch, "2026-08-05T02:00:00")
    status = psrv.get_pipeline_status()
    assert status["sessions"]["cn"]["stale"] is True
    assert "08:30+1h" in status["sessions"]["cn"]["stale_reason"]
    assert status["sessions"]["us"]["stale"] is True


@pytest.mark.unit
def test_staleness_not_flagged_on_weekend_or_before_deadline(psrv, monkeypatch):
    # Saturday in both session timezones ⇒ never stale.
    _clock(psrv, monkeypatch, "2026-08-08T14:00:00")
    status = psrv.get_pipeline_status()
    assert status["sessions"]["cn"]["stale"] is False
    assert status["sessions"]["us"]["stale"] is False
    # Wednesday 08:00 us-local: before 08:30+1h ⇒ not yet stale.
    _clock(psrv, monkeypatch, "2026-08-05T12:00:00")
    assert psrv.get_pipeline_status()["sessions"]["us"]["stale"] is False


@pytest.mark.unit
def test_a_nyse_holiday_is_stale_for_cn_only(psrv, monkeypatch):
    _clock(psrv, monkeypatch, "2026-12-25T15:00:00")  # Christmas Friday: NY 10:00, Shanghai 23:00
    sessions = psrv.get_pipeline_status()["sessions"]
    assert sessions["us"]["stale"] is False and sessions["cn"]["stale"] is True


@pytest.mark.unit
def test_a_mainland_and_hong_kong_holiday_is_stale_for_us_only(psrv, monkeypatch):
    _clock(psrv, monkeypatch, "2027-02-08T15:00:00")  # Lunar New Year Monday: NY 10:00, Shanghai 23:00
    sessions = psrv.get_pipeline_status()["sessions"]
    assert sessions["us"]["stale"] is True and sessions["cn"]["stale"] is False


@pytest.mark.unit
def test_started_slot_suppresses_staleness_and_running_passes_through(psrv, monkeypatch):
    _clock(psrv, monkeypatch, "2026-08-05T15:00:00")  # us-local Wed 11:00
    _write_status(psrv, "us", {
        "slot": {"date": "2026-08-05", "session": "us",
                 "started_at": "2026-08-05T12:31:00Z", "finished_at": None},
        "components": {"macro_collector": {
            "status": "running", "started_at": "2026-08-05T12:31:05Z",
            "finished_at": None, "duration_s": None, "error": None}},
        "history": [],
    })
    info = psrv.get_pipeline_status()["sessions"]["us"]
    assert info["present"] is True and info["stale"] is False
    assert info["status"]["components"]["macro_collector"]["status"] == "running"
    # No completed slot yet ⇒ no end-of-slot summary line.
    assert info["summary_line"] is None


@pytest.mark.unit
def test_staleness_catches_slot_time_within_grace_of_midnight(psrv, monkeypatch):
    # Mirrors run_watchdog's two-day scan: a 23:30 slot's +1h deadline falls
    # on the NEXT calendar day, so yesterday's missed slot must still flag —
    # evaluating only today's slot would silently under-report.
    monkeypatch.setitem(psrv.PROCESS_ENV, "TRADINGAGENTS_SLOT_TIME_CN", "23:30")
    # 16:45 UTC Tue = Wed 00:45 Shanghai — past Tuesday's 00:30 deadline.
    _clock(psrv, monkeypatch, "2026-08-04T16:45:00")
    info = psrv.get_pipeline_status()["sessions"]["cn"]
    assert info["stale"] is True
    assert "2026-08-04" in info["stale_reason"]
    # A started Tuesday slot suppresses the flag.
    _write_status(psrv, "cn", {
        "slot": {"date": "2026-08-04", "session": "cn",
                 "started_at": "2026-08-04T15:31:00Z", "finished_at": None},
        "components": {}, "history": [],
    })
    assert psrv.get_pipeline_status()["sessions"]["cn"]["stale"] is False


@pytest.mark.unit
def test_slot_time_env_override_moves_the_deadline(psrv, monkeypatch):
    monkeypatch.setitem(psrv.PROCESS_ENV, "TRADINGAGENTS_SLOT_TIME_US", "13:00")
    _clock(psrv, monkeypatch, "2026-08-05T15:00:00")  # us-local Wed 11:00 < 14:00
    assert psrv.get_pipeline_status()["sessions"]["us"]["stale"] is False


@pytest.mark.unit
def test_slot_time_comes_from_the_repo_env_file(psrv, monkeypatch, tmp_path):
    """The webui task loads no .env: the page showed 08:30 for the 05:30 us slot."""
    from fastapi import HTTPException

    env = tmp_path / ".env"
    env.write_text("TRADINGAGENTS_SLOT_TIME_US=05:30\n", encoding="utf-8")
    monkeypatch.delitem(psrv.PROCESS_ENV, "TRADINGAGENTS_SKIP_DOTENV")
    _clock(psrv, monkeypatch, "2026-08-05T10:31:00")  # Wednesday, New York 06:31
    sessions = psrv.get_pipeline_status()["sessions"]
    assert (sessions["us"]["slot_time"], sessions["us"]["stale"]) == ("05:30", True)
    assert sessions["cn"]["slot_time"] == "08:30"
    env.write_text('TRADINGAGENTS_SLOT_TIME_US="05:30"\n', encoding="utf-8")  # the slots stop on the quotes
    for page in (psrv.get_pipeline_status, psrv.get_pipeline_decisions):
        with pytest.raises(HTTPException, match="invalid slot_time '\"05:30\"'"):
            page()


@pytest.mark.unit
@pytest.mark.parametrize("broken", ["TRADINGAGENTS_SLOT_TIME_US=5:30", "TRADINGAGENTS_LEDGER_DIR=~nosuchuser/ledger"])
def test_halt_switch_works_while_another_setting_is_broken(psrv, monkeypatch, tmp_path, broken):
    """And it is set where the adapter looks for it, also when only the .env names the state dir."""
    from fastapi import HTTPException

    state = tmp_path / "elsewhere"
    (tmp_path / ".env").write_text(f"{broken}\nTRADINGAGENTS_STATE_DIR={state}\n", encoding="utf-8")
    for key in ("TRADINGAGENTS_SKIP_DOTENV", "TRADINGAGENTS_STATE_DIR"):
        monkeypatch.delitem(psrv.PROCESS_ENV, key)
    with pytest.raises(HTTPException, match="pipeline settings: "):
        psrv.get_pipeline_status()
    assert psrv.post_pipeline_halt(psrv.HaltPayload(halted=True)) == {"halted": True, "path": str(state / "EXECUTION_HALT")}
    assert (state / "EXECUTION_HALT").exists() and psrv.get_pipeline_halt()["halted"] is True
    assert psrv.post_pipeline_halt(psrv.HaltPayload(halted=False))["halted"] is False


@pytest.mark.unit
@pytest.mark.parametrize("content, reason", [
    (b"TRADINGAGENTS_STATE_DIR=~nosuchuser/x", "home directory"),
    (b"TRADINGAGENTS_STATE_DIR\xb2=/data/x", "decode"),
    ("TRADINGAGENTS_STATE_DIR=/data/x".encode("utf-16"), "decode"),
    ("TRADINGAGENTS_STATE_DIR=/data/x".encode("utf-16-le"), "unusable line"),
    (None, "directory"),  # a file that cannot be read
    (b"TRADINGAGENTS_STATE_DIR=TMP/.env", "Not a directory|File exists"),
])
def test_halt_switch_never_reports_a_halt_no_job_would_see(psrv, monkeypatch, tmp_path, content, reason):
    from fastapi import HTTPException

    if content is None:
        (tmp_path / ".env").mkdir()
    else:
        (tmp_path / ".env").write_bytes(content.replace(b"TMP", str(tmp_path).encode()))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # of the default state dir
    for key in ("TRADINGAGENTS_SKIP_DOTENV", "TRADINGAGENTS_STATE_DIR"):
        monkeypatch.delitem(psrv.PROCESS_ENV, key)
    before = sorted(tmp_path.rglob("*"))
    for answer in (psrv.get_pipeline_halt, lambda: psrv.post_pipeline_halt(psrv.HaltPayload(halted=True))):
        with pytest.raises(HTTPException, match=f"check EXECUTION_HALT by hand: .*({reason})"):
            answer()
    assert sorted(tmp_path.rglob("*")) == before


@pytest.mark.unit
@pytest.mark.parametrize("step, wanted", [("write_text", True), ("unlink", False)])
def test_halt_switch_tells_why_it_cannot_change_the_file(psrv, monkeypatch, step, wanted):
    from fastapi import HTTPException

    psrv.post_pipeline_halt(psrv.HaltPayload(halted=not wanted))
    monkeypatch.setattr(Path, step, mock.Mock(side_effect=PermissionError(13, "Permission denied")))
    with pytest.raises(HTTPException, match="check EXECUTION_HALT by hand: .*Permission denied"):
        psrv.post_pipeline_halt(psrv.HaltPayload(halted=wanted))
    assert psrv.get_pipeline_halt()["halted"] is not wanted


@pytest.mark.unit
def test_settings_resolve_line_by_line_as_for_the_slots(psrv, monkeypatch, tmp_path):
    from pipeline import orchestrator

    (tmp_path / ".env").write_text(
        '# A=0\nA=\nA=1\nA=2\n B = 3 \nC="4"\nexport D=5\nE\nF=6=7\nG=8\n', encoding="utf-8")
    monkeypatch.setattr(orchestrator, "__file__", str(tmp_path / "pipeline" / "orchestrator.py"))
    monkeypatch.setattr(psrv, "PROCESS_ENV", {"G": "0"})
    with mock.patch.dict(os.environ, {"G": "0"}, clear=True):
        orchestrator._load_repo_dotenv()
        slots = dict(os.environ)
    assert psrv._settings_env() == slots == {"A": "1", "B": "3", "C": '"4"', "export D": "5", "F": "6=7", "G": "0"}
    for line in ("=5", "A\0B=5", "I=5\0"):  # what stops a slot stops the pages
        (tmp_path / ".env").write_text(line, encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=True), pytest.raises((OSError, ValueError)):
            orchestrator._load_repo_dotenv()
        with pytest.raises(ValueError, match="unusable line in .env"):
            psrv._settings_env()
    psrv.PROCESS_ENV["TRADINGAGENTS_SKIP_DOTENV"] = "1"
    assert psrv._settings_env() == psrv.PROCESS_ENV


@pytest.mark.unit
def test_an_edited_env_file_counts_after_a_page_has_loaded_it(tmp_path):
    """The briefs page imports tradingagents, which loads the .env into the server's os.environ for good."""
    probe = """
import json, os
from pathlib import Path
import webui.server as server
server.PROCESS_ENV.pop("TRADINGAGENTS_SKIP_DOTENV")  # set so that the import reads no real .env
server.ENV_PATH = Path(".env").resolve()
def us_slot(text):
    server.ENV_PATH.write_text(text)
    try:
        return server.get_pipeline_status()["sessions"]["us"]["slot_time"]
    except server.HTTPException as exc:
        return exc.detail
seen = [us_slot("TRADINGAGENTS_SLOT_TIME_US=05:30")]
server.list_pipeline_briefs()
seen.append(os.environ["TRADINGAGENTS_SLOT_TIME_US"])
print(json.dumps([*seen, us_slot("TRADINGAGENTS_SLOT_TIME_US=6:00"), us_slot("TRADINGAGENTS_SLOT_TIME_US=06:00"), us_slot("")]))
"""
    root = Path(__file__).resolve().parent.parent
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRADINGAGENTS_")}
    env |= {"PYTHONPATH": str(root), "HOME": str(tmp_path), "TRADINGAGENTS_SKIP_DOTENV": "1"}
    out = subprocess.run([sys.executable, "-c", probe], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    reason = "pipeline settings: invalid slot_time '6:00' — expected 'HH:MM' (24h)"
    assert json.loads(out.stdout) == ["05:30", "05:30", reason, "06:00", "08:30"]


@pytest.mark.unit
def test_summary_line_mirrors_end_of_slot_format(psrv, monkeypatch):
    _clock(psrv, monkeypatch, "2026-08-08T14:00:00")
    _write_status(psrv, "us", {
        "slot": {"date": "2026-08-05", "session": "us",
                 "started_at": "2026-08-05T12:31:00Z",
                 "finished_at": "2026-08-05T13:40:00Z"},
        "components": {
            "macro_collector": {"status": "ok", "error": None},
            "macro_evaluator": {"status": "warn", "error": "verdict=fail: 2 flagged claims"},
            "pool_builder": {"status": "failed", "error": "boom"},
        },
        "history": [],
    })
    line = psrv.get_pipeline_status()["sessions"]["us"]["summary_line"]
    assert line == "slot us 2026-08-05: 1 ok, 1 warn, 1 failed; failures: pool_builder"


# ---------------------------------------------------------------------------
# Page 2 — pool view
# ---------------------------------------------------------------------------


def _write_pool(psrv, session, name, pool):
    pool_dir = psrv._state_dir_for_tests / "pools" / session
    pool_dir.mkdir(parents=True, exist_ok=True)
    (pool_dir / name).write_text(json.dumps(pool), encoding="utf-8")


@pytest.mark.unit
def test_pool_renders_latest_file_with_carried_forward_badge(psrv):
    _write_pool(psrv, "us", "2026-08-01.json", {"carried_forward": False, "core": []})
    _write_pool(psrv, "us", "2026-08-03.json", {
        "as_of_date": "2026-08-03", "session": "us",
        "generated_at": "2026-08-03T12:31:00Z", "generator": "claude-deep-search",
        "carried_forward": True,
        "core": [{"ticker": "NVDA", "note": "holding", "score": 6.8}],
        "opportunity": [{
            "ticker": "AVGO", "score": 7.5, "catalyst_type": "earnings",
            "rationale": "earnings beat setup", "citations": ["https://x"],
            "entered_on": "2026-08-01", "low_score_streak": 0, "gate_fail_streak": 0,
            "technical": {
                "gate": "pass",
                "boll_daily": {"close": 291.2, "mid": 285.1, "upper": 301.4, "lower": 268.8},
                "boll_weekly": {"close": 291.2, "mid": 262.0, "upper": 315.5, "lower": 208.4},
                "avg_dollar_volume_20d": 41200000.0,
                "volume_ratio_5d_20d": 1.35,
            },
        }],
        "watch": [{"ticker": "MRVL", "score": 6.2, "catalyst_type": "product",
                   "rationale": "watching", "citations": ["https://y"],
                   "technical": {"gate": "watch"}}],
        "removed": [{"ticker": "SMCI", "reason": "score<4.0 for 3 sessions",
                     "last_score": 3.1}],
    })
    result = psrv.get_pipeline_pool("us")
    assert result["present"] is True and result["file"] == "2026-08-03.json"
    assert result["carried_forward"] is True
    pool = result["pool"]
    assert [e["ticker"] for e in pool["core"]] == ["NVDA"]
    assert pool["core"][0]["score"] == 6.8  # informative core score surfaced
    tech = pool["opportunity"][0]["technical"]
    assert tech["boll_daily"]["mid"] == 285.1
    assert tech["avg_dollar_volume_20d"] == 41200000.0
    assert pool["removed"][0]["reason"].startswith("score<4.0")


@pytest.mark.unit
def test_pool_unknown_session_404(psrv):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        psrv.get_pipeline_pool("uk")
    assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# Page 3 — briefs + eval verdicts (hash binding via brief_evals)
# ---------------------------------------------------------------------------


def _write_brief(psrv, rel, body, verdict=None, *, bind_hash=True, flagged=None):
    if rel.startswith("ticker/"):
        path = psrv._state_dir_for_tests / "ticker_briefs" / rel[len("ticker/"):]
    else:
        path = psrv._state_dir_for_tests / "macro_briefs" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    if verdict is not None:
        digest = hashlib.sha256(body.encode()).hexdigest() if bind_hash else "0" * 64
        eval_path = path.with_name(path.stem + ".eval.json")
        eval_path.write_text(json.dumps({
            "brief_sha256": digest, "verdict": verdict,
            "flagged_claims": flagged or [],
        }), encoding="utf-8")
    return path


@pytest.mark.unit
def test_briefs_listing_with_verdicts_and_hash_binding(psrv):
    _write_brief(psrv, "2026-08-03.us.md", "# macro body", "warn",
                 flagged=[{"section": "China & Asia", "claim": "c", "issue": "i",
                           "severity": "major"}])
    # Eval bound to a DIFFERENT revision ⇒ verdict must read missing.
    _write_brief(psrv, "2026-08-04.us.md", "# newer body", "pass", bind_hash=False)
    _write_brief(psrv, "ticker/NVDA/2026-08-03.md", "# nvda body", "pass")
    _write_brief(psrv, "ticker/0700.HK/2026-08-03.md", "# tencent body")  # no eval

    briefs = psrv.list_pipeline_briefs()
    macro = {b["name"]: b for b in briefs["macro"]}
    assert macro["2026-08-03.us.md"]["verdict"] == "warn"
    assert macro["2026-08-03.us.md"]["session"] == "us"
    assert macro["2026-08-04.us.md"]["verdict"] == "missing"  # revision binding
    ticker = {b["name"]: b for b in briefs["ticker"]}
    assert ticker["NVDA/2026-08-03.md"]["verdict"] == "pass"
    assert ticker["NVDA/2026-08-03.md"]["session"] == "us"
    assert ticker["0700.HK/2026-08-03.md"]["verdict"] == "missing"
    assert ticker["0700.HK/2026-08-03.md"]["session"] == "cn"


@pytest.mark.unit
def test_brief_detail_renders_markdown_and_flagged_claims(psrv):
    _write_brief(psrv, "2026-08-03.us.md", "## Monetary Policy & Rates\nbody", "warn",
                 flagged=[{"section": "Growth & Earnings", "claim": "x", "issue": "y",
                           "severity": "major"}])
    detail = psrv.get_pipeline_brief(kind="macro", name="2026-08-03.us.md")
    assert "Monetary Policy" in detail["markdown"]
    assert detail["verdict"] == "warn"
    assert detail["flagged_claims"][0]["severity"] == "major"


@pytest.mark.unit
def test_brief_detail_blocks_path_traversal(psrv, tmp_path):
    from fastapi import HTTPException

    (tmp_path / "secret.md").write_text("secret", encoding="utf-8")
    for name in ("../secret.md", "../../secret.md"):
        with pytest.raises(HTTPException) as exc:
            psrv.get_pipeline_brief(kind="macro", name=name)
        assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# Pages 4 + 5 — ledger-backed endpoints
# ---------------------------------------------------------------------------


def _write_ledger(psrv, name, rows):
    ledger = psrv._state_dir_for_tests / "ledger"
    ledger.mkdir(exist_ok=True)
    (ledger / name).write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def _seed_ledger(psrv):
    from tests.test_webui_aggregates import DECISIONS, ORDERS, OUTCOMES

    _write_ledger(psrv, "decisions.jsonl", DECISIONS)
    _write_ledger(psrv, "orders.jsonl", ORDERS)
    _write_ledger(psrv, "outcomes.jsonl", OUTCOMES)


@pytest.mark.unit
def test_ab_endpoint_serves_aggregates_and_never_persists(psrv):
    _seed_ledger(psrv)
    ledger = psrv._state_dir_for_tests / "ledger"
    before = sorted(p.name for p in ledger.iterdir())
    result = psrv.get_pipeline_ab()
    assert result["present"] is True
    assert result["pair_count"] == 2
    assert result["direction_agreement"]["all"] == pytest.approx(0.5)
    assert result["caveats"]  # rendered with the numbers
    # Filters pass through to the pure function.
    paired = psrv.get_pipeline_ab(paired_only=True)
    assert paired["row_counts"]["used"] == 4
    preset = psrv.get_pipeline_ab(preset="p2")
    assert preset["arms"]["feeds"]["all"]["n_rows"] == 1
    # No aggregate is ever persisted: the ledger dir is untouched.
    assert sorted(p.name for p in ledger.iterdir()) == before


@pytest.mark.unit
def test_decisions_join_and_filters(psrv):
    _seed_ledger(psrv)
    all_rows = psrv.get_pipeline_decisions()
    assert all_rows["present"] is True and len(all_rows["rows"]) == 9
    assert "never auto-executed" in all_rows["manual_note"].lower()
    by_id = {row["run_id"]: row for row in all_rows["rows"]}
    # Join rule: r3 derived filled (submit + later fill refresh), r5 only
    # submitted, r4 dry-run, r6 skipped with reason, r8 no order rows.
    assert by_id["2026-08-03-us-NVDA-brief-2"]["execution"]["state"] == "filled"
    assert by_id["2026-08-03-us-AMD-brief-1"]["execution"]["state"] == "submitted"
    assert by_id["2026-08-03-us-NVDA-feeds-2"]["execution"]["state"] == "dry_run"
    assert by_id["2026-08-03-us-AMD-feeds-1"]["execution"]["skip_reasons"] == [
        "EXECUTION_HALT active"
    ]
    assert by_id["2026-08-03-us-MSFT-brief-1"]["execution"]["state"] == "none"
    # What a HOLD means, on HOLD rows only.
    assert {run: row["hold"] for run, row in by_id.items() if row["hold"]} == {
        "2026-08-03-us-MSFT-brief-1": {"label": "不买", "condition": None, "declined": None}}
    # Outcomes join uses the latest settled row.
    assert by_id["2026-08-03-us-NVDA-brief-2"]["outcome"]["returns"]["d1"] == 0.02
    # Filters: date/session/ticker/arm (ticker case-insensitive).
    assert len(psrv.get_pipeline_decisions(date="2026-08-04")["rows"]) == 1
    assert len(psrv.get_pipeline_decisions(ticker="nvda")["rows"]) == 5
    assert len(psrv.get_pipeline_decisions(arm="feeds")["rows"]) == 4
    assert len(psrv.get_pipeline_decisions(session="cn")["rows"]) == 0


# ---------------------------------------------------------------------------
# Write action 1 — EXECUTION_HALT toggle (round-trip + visibility everywhere)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_halt_filename_matches_the_adapter_kill_switch(psrv):
    from pipeline.execution_adapter import HALT_FILENAME

    assert psrv.HALT_FILENAME == HALT_FILENAME


@pytest.mark.unit
def test_halt_toggle_round_trip_and_visibility_on_every_page(psrv, monkeypatch):
    _clock(psrv, monkeypatch, "2026-08-08T14:00:00")
    halt_file = psrv._state_dir_for_tests / "EXECUTION_HALT"
    assert psrv.get_pipeline_halt()["halted"] is False

    assert psrv.post_pipeline_halt(psrv.HaltPayload(halted=True))["halted"] is True
    assert halt_file.exists()
    halt_file.write_text("set by hand", encoding="utf-8")
    assert psrv.post_pipeline_halt(psrv.HaltPayload(halted=True))["halted"] is True
    assert halt_file.read_text(encoding="utf-8") == "set by hand"  # a halt in force stays as it is
    # While halted, every page's payload carries the banner flag.
    assert psrv.get_pipeline_status()["halted"] is True
    assert psrv.get_pipeline_pool("us")["halted"] is True
    assert psrv.list_pipeline_briefs()["halted"] is True
    assert psrv.get_pipeline_ab()["halted"] is True
    assert psrv.get_pipeline_decisions()["halted"] is True

    assert psrv.post_pipeline_halt(psrv.HaltPayload(halted=False))["halted"] is False
    assert not halt_file.exists()
    assert psrv.get_pipeline_status()["halted"] is False


# ---------------------------------------------------------------------------
# Write action 2 — manual analysis trigger (subprocess faked)
# ---------------------------------------------------------------------------


def _wait_trigger(psrv, trigger_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = psrv.get_pipeline_trigger(trigger_id)
        if run["status"] != "running":
            return run
        time.sleep(0.01)
    raise AssertionError("trigger did not finish")


@pytest.mark.unit
def test_manual_trigger_invokes_runner_with_exact_argv(psrv, monkeypatch):
    import sys

    calls = []

    def fake_run(argv):
        calls.append(argv)
        return 0, '{"planned": 1, "completed": 1}', ""

    monkeypatch.setattr(psrv, "_run_trigger_subprocess", fake_run)
    response = psrv.post_pipeline_trigger(
        psrv.PipelineTriggerPayload(ticker="nvda", date="2026-08-03")
    )
    assert "never auto-executed" in response["note"].lower()
    run = _wait_trigger(psrv, response["trigger_id"])
    assert run["status"] == "done"
    assert calls == [[
        sys.executable, "-m", "pipeline.analysis_runner",
        "--session", "us", "--date", "2026-08-03", "--ticker", "NVDA",
    ]]


@pytest.mark.unit
def test_manual_trigger_runs_with_the_slots_settings(psrv, monkeypatch, tmp_path):
    """With the server's own env the runner knew no model ladder, and the run went to DeepSeek."""
    from pipeline.analysis_runner import load_settings
    from pipeline.config import load_config

    ledger = tmp_path / "ledger"
    (tmp_path / ".env").write_text(
        f"TRADINGAGENTS_LLM_ROUTING=ladder\nTRADINGAGENTS_LEDGER_DIR={ledger}\n", encoding="utf-8")
    monkeypatch.delitem(psrv.PROCESS_ENV, "TRADINGAGENTS_SKIP_DOTENV")
    monkeypatch.setenv("TRADINGAGENTS_LLM_ROUTING", "deepseek")  # an older .env, loaded by another page
    envs = []
    monkeypatch.setattr(psrv.subprocess, "run", lambda argv, *, env, **_: (
        envs.append(env) or subprocess.CompletedProcess(argv, 0, "", "")))
    run = _wait_trigger(psrv, psrv.post_pipeline_trigger(psrv.PipelineTriggerPayload(ticker="NVDA"))["trigger_id"])
    assert run["status"] == "done", run
    assert load_settings(envs[0]).llm_routing == "ladder"
    assert load_config(envs[0]).ledger_dir == psrv._pipeline_config().ledger_dir == ledger  # its row shows on the page


@pytest.mark.unit
def test_manual_trigger_derives_session_and_default_date(psrv, monkeypatch):
    calls = []
    monkeypatch.setattr(
        psrv, "_run_trigger_subprocess", lambda argv: (calls.append(argv) or (0, "", ""))
    )
    # 2026-08-05 02:00 UTC is already Wed 2026-08-05 in Shanghai — the default
    # date must resolve in the SESSION timezone, and .HK derives session cn.
    _clock(psrv, monkeypatch, "2026-08-05T02:00:00")
    response = psrv.post_pipeline_trigger(psrv.PipelineTriggerPayload(ticker="0700.HK"))
    _wait_trigger(psrv, response["trigger_id"])
    assert calls[0][1:] == [
        "-m", "pipeline.analysis_runner",
        "--session", "cn", "--date", "2026-08-05", "--ticker", "0700.HK",
    ]


@pytest.mark.unit
def test_manual_trigger_validation_and_single_flight(psrv, monkeypatch):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        psrv.post_pipeline_trigger(psrv.PipelineTriggerPayload(ticker="  "))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        psrv.post_pipeline_trigger(
            psrv.PipelineTriggerPayload(ticker="NVDA", date="03/08/2026")
        )
    assert exc.value.status_code == 400
    # Single-flight: a running trigger blocks a second one.
    psrv._trigger_runs["busy"] = {"status": "running"}
    try:
        with pytest.raises(HTTPException) as exc:
            psrv.post_pipeline_trigger(psrv.PipelineTriggerPayload(ticker="NVDA"))
        assert exc.value.status_code == 409
    finally:
        psrv._trigger_runs.pop("busy", None)


@pytest.mark.unit
def test_failed_trigger_surfaces_stderr(psrv, monkeypatch):
    monkeypatch.setattr(
        psrv, "_run_trigger_subprocess",
        lambda argv: (1, "", "analysis-runner: ticker bad"),
    )
    response = psrv.post_pipeline_trigger(
        psrv.PipelineTriggerPayload(ticker="NVDA", date="2026-08-03")
    )
    run = _wait_trigger(psrv, response["trigger_id"])
    assert run["status"] == "error" and run["returncode"] == 1
    assert "analysis-runner" in run["stderr_tail"]


# ---------------------------------------------------------------------------
# R4 — localhost-only bind
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_server_binds_loopback_only(psrv, monkeypatch):
    import uvicorn

    assert psrv.HOST == "127.0.0.1"
    seen = {}

    def fake_run(app, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    psrv.main(["--port", "9999"])
    assert seen == {"host": "127.0.0.1", "port": 9999}


@pytest.mark.unit
def test_foreign_host_cannot_reach_write_endpoints(psrv):
    """DNS rebinding: a page on a foreign name resolving to 127.0.0.1 sends
    its own Host header — rejected before any endpoint runs."""
    from fastapi.testclient import TestClient

    halt = psrv._halt_path(psrv._pipeline_config())
    evil = TestClient(psrv.app, base_url="http://evil.example:8321")
    assert evil.post("/api/pipeline/halt", json={"halted": True}).status_code == 400
    assert not halt.exists()
    for host in ("http://127.0.0.1:8321", "http://localhost:8321"):
        local = TestClient(psrv.app, base_url=host)
        assert local.get("/api/pipeline/halt").status_code == 200

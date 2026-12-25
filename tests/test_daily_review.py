"""Daily post-close review and archive — specs/daily-review.md."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from pipeline import daily_review as dr
from tests.test_execution_adapter import BUY_PLAN, SELL_PLAN, write_decision
from tests.test_research_digest import (
    DAY,
    book,
    config,
    decided,
    entry,
    stage,
    ticker_brief,
    write_slot,
)

SECRET_PROSE = "a rationale only the brief body carries"


def prices_for(*tickers, moves=None):
    """Two sessions: the day before and DAY, with each ticker's % move."""
    moves = moves or {}
    out = {}
    for t in (*tickers, *dr.BENCHMARKS.values()):
        m = moves.get(t, 0.0)
        out[t] = [(date(2026, 11, 3), 100.0), (DAY, 100.0 * (1 + m / 100))]
    return out


@pytest.fixture(autouse=True)
def offline_broker(monkeypatch):
    """No test reaches Alpaca: the developer's .env keys survive conftest."""
    from pipeline import trade_notify

    built = []

    def refuse(*a, **k):
        built.append(a)
        raise RuntimeError("offline")

    monkeypatch.setattr(trade_notify, "AlpacaReadOnly", refuse)

    def no_quote(ticker):
        raise RuntimeError("offline")

    no_quote.real = dr._yahoo_quote  # for the one test that pins the reader against a fake yfinance
    monkeypatch.setattr(dr, "_yahoo_quote", no_quote)
    monkeypatch.setattr(trade_notify, "alpaca_keys", lambda: ("key", "secret"))
    monkeypatch.setattr(dr, "_sleep", lambda seconds: None)  # SPY's second Yahoo read never waits
    return built


class FakeBroker:
    def __init__(self, trading=True):
        self.trading = trading

    def account(self):
        return {"equity": "1010", "last_equity": "1000", "cash": "500", "buying_power": "900"}

    def positions(self):
        return [{"symbol": "NVDA", "qty": "2", "avg_entry_price": "100", "current_price": "103", "unrealized_pl": "6"}]

    def fills_since(self, start):
        return [{"symbol": "NVDA", "side": "buy", "qty": "2", "price": "100",
                 "transaction_time": "2026-11-04T14:50:00Z"},
                {"symbol": "MU", "side": "buy", "qty": "1", "price": "90",
                 "transaction_time": "2026-11-05T14:50:00Z"}]  # another New York day

    def is_trading_day(self, day):
        return self.trading


@pytest.fixture
def archive(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    monkeypatch.setenv(dr.ARCHIVE_ENV, str(root))
    return root


def slot(cfg):
    write_slot(cfg, briefs={"NVDA": ticker_brief("NVDA", 7.0, f"bearish — {SECRET_PROSE}."),
                            "FN": ticker_brief("FN", 2.0, "mixed — m.")}, tickers=[
        entry("NVDA", evaluate="warn", trigger="core", decide=decided(cfg, "NVDA", "BUY", "Overweight")),
        entry("FN", evaluate="skipped-below-threshold", trigger="below-threshold")])


@pytest.mark.unit
def test_the_archive_is_by_category_and_date_and_idempotent(tmp_path, archive):
    cfg = config(tmp_path)
    slot(cfg)
    orders = cfg.ledger_dir / "orders.jsonl"
    orders.write_text(json.dumps({"client_order_id": f"{DAY}-us-NVDA-entry", "kind": "submitted"}) + "\n"
                      + json.dumps({"client_order_id": "2026-11-03-us-MU-entry", "kind": "skip"}) + "\n")
    counts = dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN", moves={"FN": 8.0}))
    iso = DAY.isoformat()
    assert (archive / "macro_briefs" / iso / "us.md").exists() and (archive / "funnel" / iso / "us.json").exists()
    assert (archive / "ticker_briefs" / iso / "NVDA.md").exists()
    decisions = (archive / "decisions" / iso / "decisions.jsonl").read_text().splitlines()
    assert [json.loads(r)["ticker"] for r in decisions] == ["NVDA"]
    assert [json.loads(r)["client_order_id"] for r in
            (archive / "orders" / iso / "orders.jsonl").read_text().splitlines()] == [f"{iso}-us-NVDA-entry"]
    csv = (archive / "prices" / iso / "closes.csv").read_text()
    assert f"{iso},FN,108.0000,8.00" in csv
    assert counts["macro_briefs:missing"] >= 1  # cn macro brief absent: skipped, not an error
    before = {p: p.read_bytes() for p in archive.rglob("*") if p.is_file()}
    dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN", moves={"FN": 8.0}))
    assert {p: p.read_bytes() for p in archive.rglob("*") if p.is_file()} == before


@pytest.mark.unit
def test_facts_are_structured_and_carry_no_brief_prose(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)
    facts = dr.build_facts(cfg, DAY, prices=prices_for("NVDA", "FN", moves={"NVDA": 2.0, "FN": 8.0}))
    assert SECRET_PROSE not in json.dumps(facts, ensure_ascii=False)
    nvda = next(r for r in facts["us"]["names"] if r["ticker"] == "NVDA")
    assert (nvda["impact"], nvda["trigger"], nvda["decision"], nvda["pm_rating"]) == ("偏空", "core", "BUY", "Overweight")
    assert nvda["move_pct"] == 2.0 and nvda["excess_pct"] == 2.0
    assert [r["ticker"] for r in facts["us"]["missed_moves"]] == ["FN"]  # skipped, moved 8%


@pytest.mark.unit
def test_a_decision_on_an_older_brief_is_named(tmp_path):
    cfg = config(tmp_path)
    write_slot(cfg, briefs={}, tickers=[entry("MSFT", collect="failed", evaluate="skipped-absent", trigger="core",
                                              decide=decided(cfg, "MSFT", "BUY", "Overweight"))])
    path = cfg.ledger_dir / "decisions.jsonl"
    rows = [json.loads(r) for r in path.read_text().splitlines()]
    rows[0]["inputs"]["ticker_brief"] = {"path": "MSFT/2026-11-03.md"}
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    msft = dr.build_facts(cfg, DAY, prices=prices_for("MSFT"))["us"]["names"][0]
    assert msft["brief_used"] == "2026-11-03"


def review():
    return {"summary": "今天一笔买入。", "issues": [{"title": "分析出错", "evidence": "4/12 ERROR", "severity": "高"}],
            "verdict": "继续观察", "proposals": [], "watch": ["偏空简报区分度"]}


@pytest.mark.unit
def test_the_review_goes_to_the_trades_group_once_and_is_archived(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    sent, prompts = [], []
    text = dr.review_day(cfg, DAY, send=lambda title, t: sent.append(t),
                         runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    assert sent == [text] and text.startswith(f"🧭 每日复盘 · {DAY.isoformat()}")
    assert "策略：继续观察" in text and "• [高] 分析出错 — 4/12 ERROR" in text and "需你确认" in text
    assert SECRET_PROSE not in prompts[0] and "只提建议" in prompts[0]
    assert (archive / "reviews" / DAY.isoformat() / "review.md").read_text().startswith("🧭")
    dr.review_day(cfg, DAY, send=lambda title, t: sent.append(t), runner=lambda prompt, timeout_s: review())
    assert len(sent) == 1  # key review:<day>: exactly once


@pytest.mark.unit
def test_without_the_model_the_facts_still_go_out(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN", moves={"FN": 8.0}))
    sent = []

    def broken(prompt, timeout_s):
        raise TimeoutError("model")

    text = dr.review_day(cfg, DAY, send=lambda title, t: sent.append(t), runner=broken)
    assert "复盘模型不可用" in text and "FN +8.0%" in text and sent == [text]
    bad = dr.review_day(cfg, date(2026, 11, 5), send=None, runner=lambda prompt, timeout_s: {**review(), "verdict": "全仓买入"})
    assert "复盘模型不可用" in bad  # a verdict outside the schema is no review


@pytest.mark.unit
def test_the_watchdog_starts_the_review_once_after_the_close(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)
    spawned = []
    friday = DAY  # 2026-11-04 (a Wednesday); times below are New York
    at = lambda h, m=0: datetime(friday.year, friday.month, friday.day, h, m, tzinfo=dr.NY)  # noqa: E731
    assert not dr.maybe_start(cfg, at(16, 59), runner=lambda cfg, day: spawned.append(day))  # before 17:00 ET
    assert dr.maybe_start(cfg, at(17, 5), runner=lambda cfg, day: spawned.append(day)) and spawned == [friday]
    assert not dr.maybe_start(cfg, at(18), runner=lambda cfg, day: spawned.append(day))  # started < 2 h ago
    assert dr.maybe_start(cfg, at(19, 30), runner=lambda cfg, day: spawned.append(day))  # stuck: retried
    _started, done = dr._marks(cfg, friday)
    done.write_text("x")
    assert not dr.maybe_start(cfg, at(21), runner=lambda cfg, day: spawned.append(day)) and len(spawned) == 2
    saturday = datetime(2026, 11, 7, 23, tzinfo=timezone.utc)
    assert not dr.maybe_start(cfg, saturday, runner=lambda cfg, day: spawned.append(day))
    other = config(tmp_path / "empty")  # no us snapshot for the day: nothing to review
    assert not dr.maybe_start(other, at(18), runner=lambda cfg, day: spawned.append(day))


@pytest.mark.unit
def test_the_hourly_watchdog_asks_for_the_review(tmp_path, monkeypatch):
    from pipeline import orchestrator, research_digest, trade_notify

    calls = []
    monkeypatch.setattr(trade_notify, "run_hourly", lambda **k: None)
    monkeypatch.setattr(trade_notify, "flush_outbox", lambda *a: None)
    monkeypatch.setattr(research_digest, "retry_pending", lambda *a: None)
    monkeypatch.setattr(dr, "maybe_start", lambda cfg, now: calls.append(now))
    cfg = config(tmp_path, lark_trades_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/abc")
    now = datetime(2026, 11, 4, 22, tzinfo=timezone.utc)
    orchestrator._hourly_trade_notifications(cfg, now)
    assert calls == [now]


@pytest.mark.unit
def test_the_digest_as_sent_is_kept_for_the_archive(tmp_path, monkeypatch):
    from pipeline import research_digest, trade_monitor

    monkeypatch.setattr(trade_monitor, "make_trades_sender", lambda c: lambda title, t: None)
    cfg = config(tmp_path, lark_trades_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/abc")
    book(cfg)
    write_slot(cfg, briefs={"MU": ticker_brief("MU", 4.0, "m — m.")},
               tickers=[entry("MU", decide=stage("HOLD", arm="brief", pm_rating="Hold"))])
    research_digest.send_digest(cfg, "us", DAY)
    kept = cfg.state_dir / "research_digest" / "us" / f"{DAY.isoformat()}.txt"
    assert kept.read_text().startswith("📊 研究摘要 · 美股")


_ = BUY_PLAN  # the shared fixtures' plan shape


@pytest.mark.unit
def test_the_by_hand_run_loads_the_repo_env(tmp_path, monkeypatch):
    from pipeline import orchestrator

    loaded, ran = [], []
    monkeypatch.setattr(orchestrator, "_load_repo_dotenv", lambda: loaded.append(1))
    monkeypatch.setattr(dr, "run", lambda cfg, day: ran.append(day) or 0)
    assert dr.main(["run", "--date", DAY.isoformat()]) == 0
    assert loaded == [1] and ran == [DAY]


@pytest.mark.unit
def test_a_broken_archive_or_macro_brief_still_sends_the_day(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setenv(dr.ARCHIVE_ENV, str(blocker / "archive"))  # an unwritable root
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    (cfg.macro_brief_dir / f"{DAY}.us.md").write_text("---\nas_of_date: 2026-13-45\n---\n")
    sent = []
    text = dr.review_day(cfg, DAY, send=lambda title, t: sent.append(t), runner=lambda prompt, timeout_s: review())
    assert sent == [text] and "策略：继续观察" in text


@pytest.mark.unit
def test_a_brief_less_name_that_moved_is_a_missed_move(tmp_path):
    cfg = config(tmp_path)
    write_slot(cfg, briefs={}, tickers=[
        entry("MSFT", collect="failed", evaluate="skipped-absent", trigger="core"),
        {"ticker": "ORCL", "layer": "watch", "stages": {"collect": stage("not-collected-watch")}}])
    facts = dr.build_facts(cfg, DAY, prices=prices_for("MSFT", "ORCL", moves={"MSFT": -17.0, "ORCL": 8.0}))
    missed = {r["ticker"]: r for r in facts["us"]["missed_moves"]}
    assert set(missed) == {"MSFT", "ORCL"} and missed["ORCL"]["collect"] == "not-collected-watch"


@pytest.mark.unit
def test_re_archiving_never_replaces_good_files_with_empty_ones(tmp_path, archive):
    cfg = config(tmp_path)
    slot(cfg)
    dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN"))
    iso = DAY.isoformat()
    kept = {p: p.read_bytes() for p in (archive / "decisions" / iso / "decisions.jsonl",
                                        archive / "prices" / iso / "closes.csv")}
    (cfg.ledger_dir / "decisions.jsonl").write_bytes(b"\xff\xfe broken")
    counts = dr.archive_day(cfg, DAY, fetch=lambda t: (_ for _ in ()).throw(OSError("down")))
    assert {p: p.read_bytes() for p in kept} == kept
    assert counts["decisions:missing"] == 1 and counts["prices:missing"] == 1


@pytest.mark.unit
@pytest.mark.parametrize("bad", [
    {**review(), "summary": None}, {**review(), "issues": ["x"]}, {**review(), "verdict": "全仓买入"},
    {**review(), "summary": "详见 https://evil.example 。"}, {**review(), "watch": ['<at user_id="all">所有人</at>']},
    {**review(), "summary": "详见 evil.example/x。"}, {**review(), "summary": "ftp://evil.example"},
    {**review(), "summary": "[点击](evil)"}, {**review(), "summary": "见 evil.com。"},
])
def test_a_malformed_or_unsafe_review_falls_back_to_the_facts(tmp_path, archive, monkeypatch, bad):
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    sent = []
    text = dr.review_day(cfg, DAY, send=lambda title, t: sent.append(t), runner=lambda prompt, timeout_s: bad)
    assert "复盘模型不可用" in text and sent == [text] and "evil" not in text and "<at" not in text


@pytest.mark.unit
def test_a_review_call_that_used_the_web_is_rejected(monkeypatch):
    import subprocess

    from pipeline import claude_cli

    envelope = {"structured_output": review(), "modelUsage": {"m": {"webSearchRequests": 1}}, "_tool_calls": {}}
    monkeypatch.setattr(claude_cli, "claude_command", lambda *a, **k: ["claude"])
    monkeypatch.setattr(claude_cli, "call_env", lambda command: None)
    monkeypatch.setattr(claude_cli, "parse_envelope", lambda stdout: envelope)
    monkeypatch.setattr(claude_cli, "record_usage", lambda *a, **k: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="{}", stderr=""))
    with pytest.raises(RuntimeError, match="web tools"):
        dr._run_review("prompt")


@pytest.mark.unit
def test_the_scoreboard_counts_decision_day_excess_by_impact_and_rating(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)
    board = dr.build_facts(cfg, DAY, prices=prices_for("NVDA", "FN", moves={"NVDA": 3.0, "FN": -2.0, "SPY": 1.0}))
    sb = board["scoreboard"]
    assert sb["sessions"] == 1
    one = sb["horizons"]["1d"]
    assert one["impact"] == {"偏空": {"n": 1, "mean_excess_pct": 2.0, "median_excess_pct": 2.0, "trimmed_mean_excess_pct": 2.0, "tickers": 1}, "分歧": {"n": 1, "mean_excess_pct": -3.0, "median_excess_pct": -3.0, "trimmed_mean_excess_pct": -3.0, "tickers": 1}}
    assert one["pm_rating"] == {"Overweight": {"n": 1, "mean_excess_pct": 2.0, "median_excess_pct": 2.0, "trimmed_mean_excess_pct": 2.0, "tickers": 1}}
    assert one["decision"] == {"BUY": {"n": 1, "mean_excess_pct": 2.0, "median_excess_pct": 2.0, "trimmed_mean_excess_pct": 2.0, "tickers": 1}}
    assert sb["horizons"]["3d"]["impact"] == {}  # not closed yet: left out, never a partial span


@pytest.mark.unit
def test_the_usage_archive_reads_the_log_the_writer_uses_and_includes_the_review(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    log = tmp_path / "custom-usage.jsonl"
    monkeypatch.setenv("TRADINGAGENTS_CLAUDE_USAGE_LOG", str(log))
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))

    def runner(prompt, timeout_s):
        log.write_text(json.dumps({"ts": "2026-11-04T22:10:00+00:00", "component": "daily_review"}) + "\n")
        return review()

    dr.review_day(cfg, DAY, send=None, runner=runner)
    rows = (archive / "llm_usage" / DAY.isoformat() / "cli.jsonl").read_text().splitlines()
    assert [json.loads(r)["component"] for r in rows] == ["daily_review"]


@pytest.mark.unit
def test_a_comparison_or_an_exchange_symbol_is_plain_text():
    ok = dr.checked_review({**review(), "summary": "超额>2%，n<10 不足以调整；0700.HK 平稳。"})
    assert ok["summary"].startswith("超额>2%")


@pytest.mark.unit
def test_a_missing_ledger_or_an_empty_source_never_empties_the_archive(tmp_path, archive):
    cfg = config(tmp_path)
    slot(cfg)
    dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN"))
    iso = DAY.isoformat()
    kept = {p: p.read_bytes() for p in (archive / "decisions" / iso / "decisions.jsonl",
                                        archive / "ticker_briefs" / iso / "NVDA.md")}
    (cfg.ledger_dir / "decisions.jsonl").unlink()
    (cfg.ticker_brief_dir / "NVDA" / f"{iso}.md").write_text("")
    counts = dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN"))
    assert {p: p.read_bytes() for p in kept} == kept
    assert counts["decisions:missing"] == 1 and counts["ticker_briefs:missing"] >= 1


@pytest.mark.unit
def test_closes_are_merged_never_dropped(tmp_path, archive):
    cfg = config(tmp_path)
    slot(cfg)
    dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN", moves={"FN": 8.0}))
    counts = dr.archive_day(cfg, DAY, prices={"NVDA": prices_for("NVDA")["NVDA"]})  # a partial refetch
    text = (archive / "prices" / DAY.isoformat() / "closes.csv").read_text()
    assert ",FN,108.0000,8.00" in text and ",NVDA," in text and counts["prices:missing"] >= 1


@pytest.mark.unit
def test_an_unwritable_archive_leaves_the_day_for_the_retry(tmp_path, monkeypatch):
    from pipeline import trade_monitor

    cfg = config(tmp_path)
    slot(cfg)
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setenv(dr.ARCHIVE_ENV, str(blocker / "archive"))
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    monkeypatch.setattr(dr, "_run_review", lambda prompt, timeout_s: review())
    monkeypatch.setattr(trade_monitor, "make_trades_sender", lambda c: None)
    assert dr.run(cfg, DAY) == 1
    assert not dr._marks(cfg, DAY)[1].exists()  # no done mark: retried after STUCK_AFTER


@pytest.mark.unit
def test_without_a_trades_webhook_the_watchdog_still_reviews_and_archives(tmp_path, monkeypatch):
    from pipeline import orchestrator

    calls = []
    monkeypatch.setattr(dr, "maybe_start", lambda cfg, now: calls.append(now))
    cfg = config(tmp_path)  # no lark_trades_webhook_url
    now = datetime(2026, 11, 4, 22, tzinfo=timezone.utc)
    orchestrator._hourly_trade_notifications(cfg, now)
    assert calls == [now]


@pytest.mark.unit
def test_the_price_reads_share_a_budget():
    import time as _time

    def slow(ticker):
        _time.sleep(0.05)
        return [(DAY, 1.0)]

    out = dr.closes({f"T{i}" for i in range(20)}, fetch=slow, budget_s=0.12)
    assert 0 < len(out) < 20  # the rest skipped, the review goes on


@pytest.mark.unit
def test_an_empty_or_row_less_ledger_never_empties_the_archive(tmp_path, archive):
    cfg = config(tmp_path)
    slot(cfg)
    dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN"))
    dest = archive / "decisions" / DAY.isoformat() / "decisions.jsonl"
    kept = dest.read_bytes()
    assert kept
    ledger = cfg.ledger_dir / "decisions.jsonl"
    for truncated in ("", json.dumps({"date": "2026-10-01", "ticker": "X"}) + "\n", "garbage\n"):
        ledger.write_text(truncated)
        counts = dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN"))
        assert dest.read_bytes() == kept and counts["decisions:missing"] == 1


@pytest.mark.unit
def test_benchmarks_and_the_days_names_are_read_before_older_ones(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)  # DAY: NVDA, FN
    old = config(tmp_path)
    funnel = old.state_dir / "funnel" / "us"
    older = DAY.replace(day=1)
    (funnel / f"{older.isoformat()}.json").write_text(json.dumps(
        {"tickers": [{"ticker": f"A{i:02d}"} for i in range(30)]}))
    read = []

    def fetch(ticker):
        read.append(ticker)
        return [(date(2026, 11, 3), 1.0), (DAY, 1.0)]  # SPY's history complete: read once

    stats = {}
    dr.history_prices(cfg, DAY, fetch=fetch, stats=stats)
    assert read[:3] == list(dr.BENCHMARKS.values()) and set(read[3:5]) == {"NVDA", "FN"}
    assert stats == {"skipped": 0, "failed": 0, "quote_filled": 0, "quote_filled_tickers": [], "failed_tickers": {},
                     "unfilled": {}}
    stats = {}
    out = dr.closes(set(read), fetch=lambda t: [], first=read, stats=stats)
    assert out == {} and stats["failed"] == len(read)


@pytest.mark.unit
def test_a_truncated_price_read_is_a_fact_and_in_the_message(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)

    def partial(tickers, fetch=None, budget_s=0, *, first=(), stats=None, **k):
        stats.update(skipped=7, failed=1)
        return prices_for("NVDA", "FN")

    monkeypatch.setattr(dr, "closes", partial)
    prompts = []
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    assert '"price_reads": {"skipped": 7, "failed": 1, "quote_filled": 0, "quote_filled_tickers": [], "failed_tickers": {}, "unfilled": {}}' in prompts[0]
    assert "行情读取不完整：跳过 7 只、失败 1 只" in text


@pytest.mark.unit
def test_a_retry_after_an_archive_failure_reuses_the_queued_review(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setenv(dr.ARCHIVE_ENV, str(blocker / "archive"))
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    sent = []
    first, archived = dr.review_day(cfg, DAY, send=lambda title, t: sent.append(t), runner=lambda p, timeout_s: review(),
                                    return_archived=True)
    assert not archived and sent == [first]
    root = tmp_path / "archive"
    monkeypatch.setenv(dr.ARCHIVE_ENV, str(root))

    def again(prompt, timeout_s):
        raise AssertionError("no second model call")

    text, archived = dr.review_day(cfg, DAY, send=lambda title, t: sent.append(t), runner=again,
                                   return_archived=True)
    assert archived and text == first and sent == [first]
    assert (root / "reviews" / DAY.isoformat() / "review.md").read_text() == first + "\n"


@pytest.mark.unit
def test_a_past_day_run_takes_no_broker_snapshot(tmp_path, archive, monkeypatch, offline_broker):
    from pipeline import trade_monitor, trade_notify

    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    monkeypatch.setattr(dr, "_run_review", lambda prompt, timeout_s: review())
    monkeypatch.setattr(trade_monitor, "make_trades_sender", lambda c: None)
    broker = FakeBroker()
    monkeypatch.setattr(trade_notify, "AlpacaReadOnly", lambda *a: broker)
    snapshots = []
    monkeypatch.setattr(broker, "account", lambda: snapshots.append(1) or {})
    assert dr.run(cfg, DAY) == 0  # DAY is in the past
    assert snapshots == [] and not (archive / "broker").exists()


@pytest.mark.unit
def test_a_market_holiday_is_archived_not_reviewed(tmp_path, archive, monkeypatch):
    from pipeline import trade_monitor, trade_notify

    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    sent = []
    monkeypatch.setattr(trade_monitor, "make_trades_sender", lambda c: lambda title, t: sent.append(t))
    monkeypatch.setattr(trade_notify, "AlpacaReadOnly", lambda *a: FakeBroker(trading=False))

    def never(prompt, timeout_s):
        raise AssertionError("no model call on a holiday")

    monkeypatch.setattr(dr, "_run_review", never)
    assert dr.run(cfg, DAY) == 0
    assert sent == [] and dr._marks(cfg, DAY)[1].exists()
    assert (archive / "funnel" / DAY.isoformat() / "us.json").exists()
    assert not (archive / "reviews" / DAY.isoformat()).exists()


@pytest.mark.unit
def test_a_nyse_holiday_with_only_a_cn_slot_is_archived(tmp_path, archive, monkeypatch):
    """No us slot runs on it (2026-12-25), so there is no us snapshot to wait
    for; without a broker the regular calendar still says it is a holiday."""
    from pipeline import trade_monitor, trade_notify
    from pipeline.funnel import snapshot_path

    cfg = config(tmp_path)
    thanksgiving = date(2026, 11, 26)
    evening = datetime(2026, 11, 26, 18, tzinfo=dr.NY)
    assert dr.due(cfg, evening) is None  # nothing ran at all
    for day in (thanksgiving, date(2026, 11, 25)):
        path = snapshot_path(cfg.state_dir, "cn", day)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"tickers": []}')
    assert dr.due(cfg, evening) == thanksgiving  # never 11-25: a trading day's review needs its us slot
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: {})
    monkeypatch.setattr(trade_monitor, "make_trades_sender", lambda c: pytest.fail("no message on a holiday"))
    monkeypatch.setattr(trade_notify, "AlpacaReadOnly", lambda *a: (_ for _ in ()).throw(RuntimeError("no keys")))
    monkeypatch.setattr(dr, "_run_review", lambda *a, **k: pytest.fail("no model call on a holiday"))
    assert dr.run(cfg, thanksgiving) == 0
    assert (archive / "funnel" / "2026-11-26" / "cn.json").exists() and dr._marks(cfg, thanksgiving)[1].exists()
    assert dr.due(cfg, evening) is None


@pytest.mark.unit
def test_an_undone_day_is_picked_up_after_midnight_within_the_look_back(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)  # Wednesday DAY
    spawned = []
    runner = lambda cfg, day: spawned.append(day)  # noqa: E731
    thursday = datetime(2026, 11, 5, 0, 30, tzinfo=dr.NY)
    assert dr.maybe_start(cfg, thursday, runner=runner) and spawned == [DAY]
    assert not dr.maybe_start(cfg, thursday.replace(hour=1), runner=runner)  # started < 2 h ago
    sunday = datetime(2026, 11, 8, 12, tzinfo=dr.NY)  # 4 days on: past the look-back
    assert not dr.maybe_start(config(tmp_path), sunday, runner=runner) and len(spawned) == 1


@pytest.mark.unit
@pytest.mark.parametrize(("undone", "today", "reached"), [
    (date(2026, 12, 18), date(2026, 12, 21), True),   # Friday, from Monday
    (date(2026, 12, 18), date(2026, 12, 22), False),  # not from Tuesday
    (date(2026, 12, 24), date(2026, 12, 28), True),   # over Christmas and the weekend
    (date(2026, 12, 24), date(2026, 12, 29), False),
    (date(2026, 9, 4), date(2026, 9, 8), True),       # over Labor Day
])
def test_the_look_back_reaches_the_session_before_a_holiday_weekend(tmp_path, undone, today, reached):
    from pipeline.funnel import snapshot_path

    cfg = config(tmp_path)
    path = snapshot_path(cfg.state_dir, "us", undone)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"tickers": []}')
    morning = datetime(today.year, today.month, today.day, 9, tzinfo=dr.NY)
    assert dr.due(cfg, morning) == (undone if reached else None)


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["见 360.hk/x", "见 例子.com/x", "见 1.2.3.4/x", "<at id=1>", "</a>", "<!-- x -->",
                                 "<table>", "</table>", "<h1>", "<object data=x>", "<li>", "<at"])
def test_hosts_and_tags_are_screened(bad):
    with pytest.raises(ValueError):
        dr.checked_review({**review(), "summary": bad})


@pytest.mark.unit
@pytest.mark.parametrize("ok", ["超额<SPY", "NVDA<SPY 2 天", "n<10", "<A股>", "NVDA<SPY 但 MU>SPY"])
def test_comparisons_pass_the_screen(ok):
    assert dr.checked_review({**review(), "summary": ok})["summary"] == ok


@pytest.mark.unit
def test_the_broker_snapshot_is_archived_and_in_the_facts(tmp_path, archive):
    cfg = config(tmp_path)
    slot(cfg)
    broker = FakeBroker()
    counts = dr.archive_day(cfg, DAY, broker=broker, prices=prices_for("NVDA", "FN"))
    folder = archive / "broker" / DAY.isoformat()
    assert json.loads((folder / "account.json").read_text())["equity"] == "1010"
    assert json.loads((folder / "positions.json").read_text())[0]["symbol"] == "NVDA"
    assert [f["symbol"] for f in json.loads((folder / "fills.json").read_text())] == ["NVDA"]  # New York day only
    assert counts["broker"] == 3
    facts = dr.build_facts(cfg, DAY, prices=prices_for("NVDA", "FN"), broker=broker)
    assert facts["account"]["equity"] == "1010" and facts["positions"][0]["qty"] == "2"
    assert [f["symbol"] for f in facts["fills"]] == ["NVDA"]

    def down(*a):
        raise ConnectionError("down")

    broken = FakeBroker()
    broken.account = broken.positions = broken.fills_since = down
    counts = dr.archive_day(cfg, DAY, broker=broken, prices=prices_for("NVDA", "FN"))
    assert counts["broker:missing"] == 3
    assert json.loads((folder / "account.json").read_text())["equity"] == "1010"  # kept


@pytest.mark.unit
def test_a_brief_write_failure_leaves_the_day_undone(tmp_path, archive):
    cfg = config(tmp_path)
    slot(cfg)
    (archive / "ticker_briefs").mkdir(parents=True)
    (archive / "ticker_briefs" / DAY.isoformat()).write_text("a file where the folder goes")
    counts = dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN"))
    assert counts.get("error")


@pytest.mark.unit
def test_a_change_never_spans_a_missing_close(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)
    bars = {"FN": [(date(2026, 11, 2), 100.0), (date(2026, 11, 3), float("nan")), (DAY, 110.0)]}
    prices = dr.closes({"FN", "SPY"}, fetch=lambda t: bars.get(t, [(date(2026, 11, 3), 1.0), (DAY, 1.0)]))
    assert dr.day_change(prices["FN"], DAY) is None
    facts = dr.build_facts(cfg, DAY, prices=prices)
    assert not facts["us"]["missed_moves"]


@pytest.mark.unit
def test_closes_hold_only_the_days_names_and_benchmarks(tmp_path, archive):
    cfg = config(tmp_path)
    slot(cfg)
    counts = dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN", "OLDNAME"))
    text = (archive / "prices" / DAY.isoformat() / "closes.csv").read_text()
    assert ",NVDA," in text and ",SPY," in text and "OLDNAME" not in text
    counts = dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN"))
    assert not counts.get("prices:missing")


@pytest.mark.unit
@pytest.mark.parametrize("big", [
    {**review(), "summary": "长" * (dr.MAX_FIELD_CHARS + 1)},
    {**review(), "watch": ["x"] * (dr.MAX_ITEMS["watch"] + 1)},
])
def test_an_oversized_review_is_cut_not_dropped(tmp_path, archive, monkeypatch, big):
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: big)
    assert "复盘模型不可用" not in text and "策略：继续观察" in text and len(text) <= dr.MAX_MESSAGE_CHARS
    checked = dr.checked_review(big)
    assert len(checked["summary"]) <= dr.MAX_FIELD_CHARS and len(checked["watch"]) <= dr.MAX_ITEMS["watch"]


@pytest.mark.unit
def test_the_message_stays_under_its_cap(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    full = {**review(), "issues": [{"title": "t" * 290, "evidence": "e" * 290, "severity": "中"}] * 8,
            "proposals": [dict.fromkeys(("change", "why", "evidence", "risk"), "p" * 290)] * 5,
            "watch": ["w" * 290] * 6}
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: full)
    assert len(text) <= dr.MAX_MESSAGE_CHARS and "复盘模型不可用" in text


@pytest.mark.unit
def test_a_change_never_spans_a_missing_bar(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)
    spy = [(date(2026, 11, 2), 1.0), (date(2026, 11, 3), 1.0), (DAY, 1.0)]
    prices = {"SPY": spy, "FN": [(date(2026, 11, 2), 100.0), (DAY, 110.0)],
              "NVDA": [(date(2026, 11, 3), 100.0), (DAY, 103.0)]}
    facts = dr.build_facts(cfg, DAY, prices=prices)
    moves = {r["ticker"]: r["move_pct"] for r in facts["us"]["names"]}
    assert moves == {"FN": None, "NVDA": 3.0} and not facts["us"]["missed_moves"]


@pytest.mark.unit
def test_errors_without_a_usage_row_are_counted_as_unrecorded(tmp_path):
    cfg = config(tmp_path)
    write_slot(cfg, briefs={"NVDA": ticker_brief("NVDA", 7.0, "bearish — x.")}, tickers=[
        entry("NVDA", evaluate="warn", trigger="core", decide=decided(cfg, "NVDA", "ERROR", None))])
    (cfg.state_dir / "llm_usage.jsonl").write_text("")
    facts = dr.build_facts(cfg, DAY, prices=prices_for("NVDA"))
    assert facts["us"]["analysis_errors"] == 1 and facts["analysis_error_kinds"] == {"unrecorded": 1}


@pytest.mark.unit
def test_the_review_schema_survives_the_strict_form():
    from pipeline.claude_cli import strict_output_schema

    text = json.dumps(strict_output_schema(dr.REVIEW_SCHEMA))
    assert "maxLength" not in text and "maxItems" not in text


@pytest.mark.unit
def test_a_bucket_shows_what_a_few_extreme_rows_do_to_its_mean():
    """2026-11-26: Underweight's 5d mean was −7.34 % from one −75 % crash in 3
    of 37 rows; the median and the trimmed mean show the rest."""
    rows = [("CAPR", -74.5), ("capr", -74.1), ("CAPR", -73.9)] + [(f"T{i}", float(i % 5 - 2)) for i in range(27)]
    stats = dr.bucket_stats(rows)
    assert stats["n"] == 30 and stats["tickers"] == 28  # CAPR's three rows are one name
    assert stats["mean_excess_pct"] == pytest.approx(-7.52, abs=0.01)
    assert stats["median_excess_pct"] == -0.5
    # 3 dropped at each end: all of CAPR, and three of the +2.0 rows.
    assert stats["trimmed_mean_excess_pct"] == pytest.approx(-0.38, abs=0.01)
    few = dr.bucket_stats([("A", -9.0), ("B", 1.0), ("C", 2.0)])  # under 10: nothing trimmed
    assert few["trimmed_mean_excess_pct"] == few["mean_excess_pct"] == -2.0 and few["median_excess_pct"] == 1.0


@pytest.mark.unit
def test_the_prompt_makes_a_proposal_hold_on_the_median_and_trimmed_mean(tmp_path, archive, monkeypatch):
    """The prompt the model gets names the robust fields its facts carry, and
    a pattern that reverses or vanishes on them is a watch item only."""
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    prompts = []
    dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    prompt = prompts[0]
    facts = json.loads(prompt[prompt.index('{"date"'):])
    bucket = facts["scoreboard"]["horizons"]["1d"]["decision"]["BUY"]
    assert set(bucket) == {"n", "mean_excess_pct", "median_excess_pct", "trimmed_mean_excess_pct", "tickers"}
    rules = prompt[:prompt.index('{"date"')]
    for field in ("median_excess_pct", "trimmed_mean_excess_pct", "tickers"):
        assert field in rules
    assert "依据还必须同时引用中位数和截尾均值" in rules
    assert "在中位数或截尾均值上方向相反或基本消失时，不得据此提出策略改动，只能列入 watch" in rules


@pytest.mark.unit
def test_the_prompt_itself_shows_no_dotted_path_and_forbids_one(tmp_path, archive, monkeypatch):
    """2026-11-27: the model quoted ``us.macro`` and ``price_reads.failed``, the
    host check dropped the review — the prompt's own ``scoreboard.horizons``
    had shown it the form. The text around the facts shows none and says why."""
    from pipeline.research_digest import _DOMAIN, _SYMBOL

    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    prompts = []
    dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    rules = prompts[0][:prompts[0].index('{"date"')]
    assert [t for t in _DOMAIN.findall(rules) if not _SYMBOL.fullmatch(t)] == []
    assert "不要用点号把几个字段名连起来" in " ".join(rules.split())


@pytest.mark.unit
def test_a_rejected_review_is_retried_once_and_told_which_rule_failed(tmp_path, archive, monkeypatch, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="pipeline.daily_review")
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    calls = []
    answers = iter([{**review(), "summary": "us.macro 为 fail，所有股票只跑了 feeds 组。"}, review()])

    def runner(prompt, timeout_s):
        calls.append((prompt, timeout_s))
        return next(answers)

    text = dr.review_day(cfg, DAY, send=None, runner=runner)
    assert "复盘模型不可用" not in text and "总结：今天一笔买入。" in text and "us.macro" not in text
    (first, first_timeout), (second, second_timeout) = calls
    assert first_timeout == dr.REVIEW_TIMEOUT_S
    assert second == first + dr.REVIEW_RETRY_NOTE.format(reason="a review field carries a host")
    assert dr.REVIEW_RETRY_MIN_S <= second_timeout <= dr.REVIEW_TIMEOUT_S
    assert "rejected (a review field carries a host) — retrying once" in caplog.text


@pytest.mark.unit
def test_the_retry_shares_the_budget_and_only_a_rejection_earns_one():
    now = [1000.0]

    def clock():
        return now[0]

    def calls_to(answers, spend=0.0):
        seen = []

        def call(prompt, timeout_s):
            seen.append(timeout_s)
            now[0] += spend
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        return call, seen

    bad = {**review(), "summary": "详见 evil.com/x"}
    call, seen = calls_to([bad, review()], spend=40.0)  # the retry gets what is left
    assert dr.reviewed(call, "p", clock=clock)["summary"] == "今天一笔买入。"
    assert seen == [dr.REVIEW_TIMEOUT_S, dr.REVIEW_TIMEOUT_S - 40.0]
    call, seen = calls_to([bad, bad])  # rejected twice: no third call
    with pytest.raises(dr.ReviewRejected):
        dr.reviewed(call, "p", clock=clock)
    assert len(seen) == 2
    spent = dr.REVIEW_TIMEOUT_S - dr.REVIEW_RETRY_MIN_S + 1
    call, seen = calls_to([bad, review()], spend=spent)  # too little left: no retry
    with pytest.raises(dr.ReviewRejected):
        dr.reviewed(call, "p", clock=clock)
    assert len(seen) == 1
    call, seen = calls_to([TimeoutError("model"), review()])  # not a rejection: no retry
    with pytest.raises(TimeoutError):
        dr.reviewed(call, "p", clock=clock)
    assert len(seen) == 1


@pytest.mark.unit
def test_the_scoreboard_counts_multi_session_excess_once_closed(tmp_path):
    from datetime import timedelta

    cfg = config(tmp_path)
    slot(cfg)  # DAY: NVDA BUY (偏空 brief), FN not analysed (分歧)
    days = [date(2026, 11, 3), DAY, DAY + timedelta(days=1), DAY + timedelta(days=2), DAY + timedelta(days=5),
            DAY + timedelta(days=6)]
    nvda = [100, 101, 102, 104, 103, 99]
    spy = [100, 100, 101, 101, 102, 102]
    prices = {"NVDA": list(zip(days, map(float, nvda), strict=True)),
              "FN": list(zip(days[:3] + days[4:], (50.0, 50.0, 51.0, 49.0, 48.0), strict=True)),  # no bar on day 3
              **{b: [(d, 1.0) for d in days] for b in dr.BENCHMARKS.values()}}
    prices["SPY"] = list(zip(days, map(float, spy), strict=True))
    board = dr.build_facts(cfg, DAY, prices=prices)["scoreboard"]["horizons"]
    assert board["3d"]["decision"] == {"BUY": {"n": 1, "mean_excess_pct": 3.0, "median_excess_pct": 3.0, "trimmed_mean_excess_pct": 3.0, "tickers": 1}}  # 104/100 vs 101/100
    assert board["5d"]["impact"] == {"偏空": {"n": 1, "mean_excess_pct": -3.0, "median_excess_pct": -3.0, "trimmed_mean_excess_pct": -3.0, "tickers": 1},  # 99/100 vs 102/100
                                     "分歧": {"n": 1, "mean_excess_pct": -6.0, "median_excess_pct": -6.0, "trimmed_mean_excess_pct": -6.0, "tickers": 1}}  # FN 48/50: both ends present
    assert dr.forward_excess(prices, "FN", "us", DAY, 3) is None  # its end close is missing
    assert dr.forward_excess(prices, "FN", "us", DAY, 2) == pytest.approx(1.0)
    no_start = {**prices, "NVDA": prices["NVDA"][1:]}  # the close before the decision day is missing
    assert dr.forward_excess(no_start, "NVDA", "us", DAY, 3) is None


@pytest.mark.unit
def test_the_cn_benchmark_is_the_csi300_etf():
    assert dr.BENCHMARKS["cn"] == "510300.SS"
    assert dr._benchmark("600183.SS", "cn") == "510300.SS" and dr._benchmark("0700.HK", "cn") == "2800.HK"


@pytest.mark.unit
def test_the_prompt_judges_on_multi_session_horizons(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    prompts = []
    dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    assert "以 3d/5d 为准" in prompts[0] and '"horizons"' in prompts[0]


AFTER_ALL_CLOSES = datetime(2026, 11, 4, 22, tzinfo=timezone.utc)  # 17:00 New York, 06:00 next day in Asia
#: The day's closing trade time per market, in UTC.
CLOSE_TRADE = {"510300.SS": datetime(2026, 11, 4, 7, 0, tzinfo=timezone.utc),   # 15:00 Shanghai
               "^HSI": datetime(2026, 11, 4, 8, 8, tzinfo=timezone.utc),        # 16:08 Hong Kong
               "SPY": datetime(2026, 11, 4, 21, 0, tzinfo=timezone.utc)}        # 16:00 New York


@pytest.mark.unit
@pytest.mark.parametrize(("ticker", "series"), [
    ("510300.SS", [(date(2026, 11, 3), 4.13), (DAY, float("nan"))]),  # listed with a NaN close
    ("^HSI", [(date(2026, 11, 3), 24448.95)]),                         # not listed at all
    ("SPY", [(date(2026, 11, 3), 752.69), (DAY, float("nan"))]),
])
def test_a_late_listed_close_is_filled_from_the_quote_after_the_close(ticker, series):
    prev = series[0][1]
    quote = lambda t: (prev * 1.01, CLOSE_TRADE[t], prev)  # noqa: E731
    stats = {}
    out = dr.closes({ticker}, fetch=lambda t: series, day=DAY, quote=quote, now=AFTER_ALL_CLOSES, stats=stats)
    assert dr.day_change(out[ticker], DAY) == pytest.approx(1.0) and stats["quote_filled"] == 1
    assert stats["quote_filled_tickers"] == [ticker]


@pytest.mark.unit
def test_the_quote_never_fills_a_session_it_is_not_about():
    d1, d2 = date(2026, 11, 3), date(2026, 11, 2)
    series = [(d2, 4.130), (d1, 4.133)]  # no row for DAY
    fill = lambda q: dr.fill_day_close("510300.SS", series, DAY, AFTER_ALL_CLOSES, lambda t: q)  # noqa: E731
    on_day = CLOSE_TRADE["510300.SS"]
    assert fill((4.15, on_day, 4.133)) == (sorted([*series, (DAY, 4.15)]), True)
    # a holiday after a flat session: the last trade is the day before, whatever the prices
    assert fill((4.133, on_day - timedelta(days=1), 4.130)) == (series, False)
    # a suspended name: its last trade is days old, last == previous
    assert fill((4.133, on_day - timedelta(days=6), 4.133)) == (series, False)
    # an intraday last trade (before the close less the slack)
    assert fill((4.15, on_day - timedelta(hours=2), 4.133)) == (series, False)
    # the series misses a session: the previous close is not its last close
    assert fill((4.15, on_day, 4.20)) == (series, False)
    assert fill((float("nan"), on_day, 4.133)) == (series, False)
    before_read = datetime(2026, 11, 4, 7, 10, tzinfo=timezone.utc)  # 15:10 Shanghai: before the margin
    assert dr.fill_day_close("510300.SS", series, DAY, before_read, lambda t: (4.15, on_day, 4.133)) == (series, False)
    broken = lambda t: (_ for _ in ()).throw(ConnectionError("down"))  # noqa: E731
    assert dr.fill_day_close("510300.SS", series, DAY, AFTER_ALL_CLOSES, broken) == (series, False)
    later = [*series, (date(2026, 11, 5), 4.2)]  # a later bar: a past-day run
    assert dr.fill_day_close("510300.SS", later, DAY, AFTER_ALL_CLOSES, lambda t: (4.15, on_day, 4.133))[1] is False
    kept = [*series, (DAY, 4.14)]  # a listed close is never replaced
    assert dr.fill_day_close("510300.SS", kept, DAY, AFTER_ALL_CLOSES, lambda t: (4.15, on_day, 4.133)) == (kept, False)


@pytest.mark.unit
def test_only_the_benchmarks_and_the_days_names_ask_for_a_quote(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)  # DAY: NVDA, FN
    funnel = cfg.state_dir / "funnel" / "us"
    (funnel / f"{DAY.replace(day=1).isoformat()}.json").write_text(json.dumps({"tickers": [{"ticker": "OLD"}]}))
    asked = []

    def quote(t):
        asked.append(t)
        raise RuntimeError("offline")

    import functools
    from unittest import mock

    with mock.patch.object(dr, "_yahoo_quote", quote), \
            mock.patch.object(dr, "closes", functools.partial(dr.closes, now=AFTER_ALL_CLOSES)):
        dr.history_prices(cfg, DAY, fetch=lambda t: [(date(2026, 11, 3), 1.0)])
    assert sorted(asked) == sorted({*dr.BENCHMARKS.values(), "NVDA", "FN"})


@pytest.mark.unit
def test_the_core_off_session_is_marked_as_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_CORE_ANALYSIS_SESSIONS", "us")
    cfg = config(tmp_path)
    slot(cfg)
    facts = dr.build_facts(cfg, DAY, prices=prices_for("NVDA", "FN"))
    assert facts["us"]["core_analysed"] is True and facts["cn"]["core_analysed"] is False
    assert "core-session-off" in dr.REVIEW_PROMPT and "不要当作问题" in dr.REVIEW_PROMPT


@pytest.mark.unit
def test_the_quote_reader_maps_yahoos_chart_metadata(monkeypatch):
    import yfinance

    class FakeTicker:
        history_metadata = {"regularMarketPrice": 749.92, "regularMarketTime": 1794344400, "previousClose": 752.69}

        def __init__(self, ticker):
            pass

        def history(self, **kwargs):
            return None

    monkeypatch.setattr(yfinance, "Ticker", FakeTicker)
    price, traded, previous = dr._yahoo_quote.real("SPY")
    assert (price, previous) == (749.92, 752.69)
    assert traded == datetime(2026, 11, 10, 21, 0, tzinfo=timezone.utc)


@pytest.mark.unit
def test_a_shortened_session_is_not_filled():
    series = [(date(2026, 11, 3), 752.69)]
    early = datetime(2026, 11, 4, 18, 0, tzinfo=timezone.utc)  # 13:00 New York: an early close's last trade
    assert dr.fill_day_close("SPY", series, DAY, AFTER_ALL_CLOSES, lambda t: (760.0, early, 752.69)) == (series, False)


@pytest.mark.unit
def test_a_junk_core_sessions_config_leaves_core_analysed_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_CORE_ANALYSIS_SESSIONS", "jp")
    cfg = config(tmp_path)
    slot(cfg)
    facts = dr.build_facts(cfg, DAY, prices=prices_for("NVDA", "FN"))
    assert facts["us"]["core_analysed"] is None and facts["cn"]["core_analysed"] is None


@pytest.mark.unit
def test_an_archive_that_fetches_for_itself_names_its_quote_fills(tmp_path, archive, monkeypatch):
    import functools

    cfg = config(tmp_path)
    slot(cfg)
    series = {"SPY": [(date(2026, 11, 3), 752.69), (DAY, float("nan"))]}
    monkeypatch.setattr(dr, "closes", functools.partial(dr.closes, now=AFTER_ALL_CLOSES,
                                                        quote=lambda t: (760.0, CLOSE_TRADE["SPY"], 752.69)))
    dr.archive_day(cfg, DAY, fetch=lambda t: series.get(t, [(date(2026, 11, 3), 1.0), (DAY, 1.0)]))
    assert json.loads((archive / "prices" / DAY.isoformat() / "quote_filled.json").read_text()) == ["SPY"]
    marker = archive / "prices" / DAY.isoformat() / "quote_filled.json"
    dr.archive_day(cfg, DAY, fetch=lambda t: (_ for _ in ()).throw(OSError("down")))  # a failed refetch
    assert json.loads(marker.read_text()) == ["SPY"]  # the quote-derived row is still there, so is its name
    series["SPY"] = [(date(2026, 11, 3), 752.69), (DAY, 761.0)]  # Yahoo lists the close now
    dr.archive_day(cfg, DAY, fetch=lambda t: series.get(t, [(date(2026, 11, 3), 1.0), (DAY, 1.0)]))
    assert json.loads(marker.read_text()) == []


@pytest.mark.unit
def test_a_duplicate_date_with_an_unusable_close_never_breaks_the_fill():
    d1, d2 = date(2026, 11, 2), date(2026, 11, 3)
    series = [(d1, None), (d1, 4.10), (d2, 4.13)]  # Yahoo listed 11-02 twice, once without a close
    out, filled = dr.fill_day_close("510300.SS", series, DAY, AFTER_ALL_CLOSES,
                                    lambda t: (4.15, CLOSE_TRADE["510300.SS"], 4.13))
    assert filled and out[-1] == (DAY, 4.15) and [d for d, _c in out] == [d1, d1, d2, DAY]


@pytest.mark.unit
@pytest.mark.parametrize(("ticker", "trade_utc", "market"), [
    ("0700.HK", datetime(2026, 11, 4, 8, 8, tzinfo=timezone.utc), "hk"),     # 16:08 Hong Kong
    ("300750.SZ", datetime(2026, 11, 4, 7, 0, tzinfo=timezone.utc), "cn"),   # 15:00 Shenzhen
    ("600183.SS", datetime(2026, 11, 4, 7, 0, tzinfo=timezone.utc), "cn"),
])
def test_hong_kong_and_shenzhen_names_use_their_own_close(ticker, trade_utc, market):
    assert dr._market(ticker) == market
    series = [(date(2026, 11, 3), 100.0)]
    out, filled = dr.fill_day_close(ticker, series, DAY, AFTER_ALL_CLOSES, lambda t: (101.0, trade_utc, 100.0))
    assert filled and out[-1] == (DAY, 101.0)
    # judged on New York hours, the same trade would be hours before the close: never filled
    assert dr.fill_day_close("SPY", series, DAY, AFTER_ALL_CLOSES, lambda t: (101.0, trade_utc, 100.0))[1] is False


@pytest.mark.unit
def test_the_reviews_own_quote_fills_are_named_in_the_archive(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)

    def read(tickers, fetch=None, budget_s=0, *, first=(), stats=None, **k):
        if stats is not None:
            stats.update(skipped=0, failed=0, quote_filled=1, quote_filled_tickers=["SPY"])
        return prices_for("NVDA", "FN")

    monkeypatch.setattr(dr, "closes", read)
    dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: review())
    assert json.loads((archive / "prices" / DAY.isoformat() / "quote_filled.json").read_text()) == ["SPY"]


@pytest.mark.unit
def test_a_retry_that_reads_a_listed_close_clears_the_saved_quote_fill(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    marker = archive / "prices" / DAY.isoformat() / "quote_filled.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps(["SPY"]))
    # the saved review says SPY came from the quote; the retry's own read finds it listed
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    dr.archive_day(cfg, DAY, prices=None, quote_filled=["SPY"])
    assert json.loads(marker.read_text()) == []


@pytest.mark.unit
@pytest.mark.parametrize("junk", ['[1, "SPY"]', "[null]", '{"SPY": 1}', "not json"])
def test_a_damaged_marker_never_breaks_the_archive(tmp_path, archive, junk):
    cfg = config(tmp_path)
    slot(cfg)
    marker = archive / "prices" / DAY.isoformat() / "quote_filled.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(junk)
    counts = dr.archive_day(cfg, DAY, prices=prices_for("NVDA", "FN"), quote_filled=["SPY"])
    assert not counts.get("error") and json.loads(marker.read_text()) == ["SPY"]


@pytest.mark.unit
def test_quote_fills_are_named_even_when_the_facts_build_fails(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)

    def read(tickers, fetch=None, budget_s=0, *, first=(), stats=None, **k):
        stats.update(skipped=0, failed=0, quote_filled=1, quote_filled_tickers=["SPY"])
        return prices_for("NVDA", "FN")

    def broken(*a, **k):
        raise RuntimeError("facts")

    monkeypatch.setattr(dr, "closes", read)
    monkeypatch.setattr(dr, "build_facts", broken)
    dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: review())
    assert json.loads((archive / "prices" / DAY.isoformat() / "quote_filled.json").read_text()) == ["SPY"]


@pytest.mark.unit
def test_failed_reads_and_unfilled_closes_are_named_with_their_reason():
    def fetch(ticker):
        if ticker == "NUVL":
            raise LookupError("delisted")
        if ticker == "^HSI":
            return [(date(2026, 11, 2), 24000.0)]  # the session before the day is missing too
        return [(date(2026, 11, 3), 1.0), (DAY, 1.0)]

    stats = {}
    dr.closes({"NUVL", "^HSI", "SPY"}, fetch=fetch, day=DAY, now=AFTER_ALL_CLOSES, stats=stats,
              quote=lambda t: (24100.0, CLOSE_TRADE["^HSI"], 24050.0))
    assert stats["failed_tickers"] == {"NUVL": "LookupError"}
    assert stats["unfilled"] == {"^HSI": "missed-session"}
    reasons = {}
    dr.fill_day_close("^HSI", [(date(2026, 11, 3), 24050.0)], DAY, AFTER_ALL_CLOSES,
                      lambda t: (24100.0, CLOSE_TRADE["^HSI"] - timedelta(days=1), 24050.0), reasons)
    assert reasons == {"^HSI": "quote-trade-date:2026-11-03"}


@pytest.mark.unit
def test_the_message_names_failed_reads_and_unfilled_closes():
    facts = {"date": DAY.isoformat(), "us": {}, "cn": {},
             "price_reads": {"skipped": 0, "failed": 1, "failed_tickers": {"NUVL": "LookupError"},
                             "unfilled": {"^HSI": "missed-session"}}}
    text = dr.render(DAY, facts, None)
    assert "失败：NUVL（LookupError）" in text and "当天收盘或涨跌缺失：^HSI（missed-session）" in text


@pytest.mark.unit
def test_a_likely_holiday_is_a_note_and_long_lists_are_counted():
    unfilled = {"2800.HK": "quote-trade-date:2026-11-03", "510300.SS": "missed-session",
                **{f"T{i}": "quote-unusable" for i in range(6)}}
    facts = {"date": DAY.isoformat(), "us": {}, "cn": {}, "price_reads": {"skipped": 0, "failed": 0, "unfilled": unfilled}}
    text = dr.render(DAY, facts, None)
    assert "ℹ️ 可能休市（报价停在前一交易日）：2800.HK（quote-trade-date:2026-11-03）" in text
    assert "⚠️ 当天收盘或涨跌缺失：510300.SS（missed-session）" in text and "等 7 只" in text


@pytest.mark.unit
def test_a_day_skipped_between_two_listed_sessions_reads_as_no_session():
    stats = {}
    after_next = datetime(2026, 11, 5, 10, 0, tzinfo=timezone.utc)  # 18:00 Hong Kong: 11-05 finished
    dr.closes({"2800.HK"}, fetch=lambda t: [(date(2026, 11, 3), 24000.0), (date(2026, 11, 5), 24100.0)],
              day=DAY, now=after_next, stats=stats, quote=lambda t: (_ for _ in ()).throw(AssertionError()))
    assert stats["unfilled"] == {"2800.HK": "no-session"}
    facts = {"date": DAY.isoformat(), "us": {}, "cn": {}, "price_reads": {"skipped": 0, "failed": 0, **stats}}
    assert "ℹ️ 可能休市（报价停在前一交易日）：2800.HK（no-session）" in dr.render(DAY, facts, None)


@pytest.mark.unit
def test_a_listed_day_with_an_unusable_close_is_a_fault_not_a_holiday():
    stats = {}
    dr.closes({"^HSI"}, fetch=lambda t: [(date(2026, 11, 3), 24000.0), (DAY, float("nan")), (date(2026, 11, 5), 24100.0)],
              day=DAY, now=AFTER_ALL_CLOSES, stats=stats)
    assert stats["unfilled"] == {"^HSI": "later-bar"}


@pytest.mark.unit
def test_a_us_names_gap_stays_a_fault():
    unfilled = {"SPY": "no-session", "NVDA": "quote-trade-date:2026-11-03", "2800.HK": "no-session"}
    facts = {"date": DAY.isoformat(), "us": {}, "cn": {}, "price_reads": {"skipped": 0, "failed": 0, "unfilled": unfilled}}
    text = dr.render(DAY, facts, None)
    assert "⚠️ 当天收盘或涨跌缺失：SPY（no-session）、NVDA（quote-trade-date:2026-11-03）" in text
    assert "ℹ️ 可能休市（报价停在前一交易日）：2800.HK（no-session）" in text


@pytest.mark.unit
def test_a_missing_previous_close_is_named():
    stats = {}
    dr.closes({"^HSI"}, fetch=lambda t: [(date(2026, 11, 2), 24000.0), (date(2026, 11, 3), float("nan")), (DAY, 24100.0)],
              day=DAY, now=AFTER_ALL_CLOSES, stats=stats)
    assert stats["unfilled"] == {"^HSI": "previous-close-missing"}


@pytest.mark.unit
def test_a_suspended_name_in_a_market_that_traded_is_a_fault():
    unfilled = {"0700.HK": "quote-trade-date:2026-11-03"}  # 2800.HK traded normally
    facts = {"date": DAY.isoformat(), "us": {}, "cn": {}, "price_reads": {"skipped": 0, "failed": 0, "unfilled": unfilled}}
    text = dr.render(DAY, facts, None)
    assert "⚠️ 当天收盘或涨跌缺失：0700.HK（quote-trade-date:2026-11-03）" in text and "可能休市" not in text
    both = {**unfilled, "2800.HK": "no-session"}  # the market itself did not trade: both are the holiday note
    text = dr.render(DAY, {**facts, "price_reads": {"skipped": 0, "failed": 0, "unfilled": both}}, None)
    assert "ℹ️ 可能休市（报价停在前一交易日）：0700.HK（quote-trade-date:2026-11-03）、2800.HK（no-session）" in text


@pytest.mark.unit
def test_a_running_next_session_does_not_make_the_day_a_holiday():
    series = [(date(2026, 11, 3), 24000.0), (date(2026, 11, 5), 24100.0)]
    running = datetime(2026, 11, 5, 3, 0, tzinfo=timezone.utc)  # 11:00 Hong Kong on 11-05: that session still open
    reasons = {}
    dr.fill_day_close("^HSI", series, DAY, running, lambda t: (_ for _ in ()).throw(AssertionError()), reasons)
    assert reasons == {"^HSI": "later-bar"}
    reasons = {}
    dr.fill_day_close("^HSI", series, DAY, datetime(2026, 11, 5, 10, 0, tzinfo=timezone.utc), None, reasons)
    assert reasons == {"^HSI": "no-session"}  # 18:00 Hong Kong: 11-05 finished, 11-04 still unlisted


@pytest.mark.unit
def test_an_unsafe_review_still_falls_back_and_the_log_names_the_rule(tmp_path, archive, monkeypatch, caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="pipeline.daily_review")
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: {**review(), "summary": "详见 evil.com/x"})
    assert "复盘模型不可用" in text
    assert "model unavailable (a review field is not plain text)" in caplog.text and "evil" not in caplog.text


@pytest.mark.unit
def test_each_fill_names_the_order_it_came_from(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)
    orders = {"o-stop": {"id": "o-stop", "client_order_id": "x1", "side": "sell", "order_type": "stop",
                         "order_class": "bracket", "symbol": "MSFT"},
              "o-entry": {"id": "o-entry", "client_order_id": "2026-11-04-us-NVDA-entry", "side": "buy",
                          "order_type": "limit", "order_class": "bracket", "symbol": "NVDA"}}

    class Broker(FakeBroker):
        def fills_since(self, start):
            return [{"symbol": "MSFT", "side": "sell", "qty": "16", "price": "499.4", "order_id": "o-stop",
                     "transaction_time": "2026-11-04T15:51:18Z"},
                    {"symbol": "NVDA", "side": "buy", "qty": "2", "price": "100", "order_id": "o-entry",
                     "transaction_time": "2026-11-04T14:50:00Z"},
                    {"symbol": "AMD", "side": "sell", "qty": "1", "price": "50", "order_id": "o-gone",
                     "transaction_time": "2026-11-04T16:00:00Z"}]

        def order(self, order_id):
            if order_id not in orders:
                raise LookupError(order_id)
            return orders[order_id]

    facts = dr.build_facts(cfg, DAY, prices=prices_for("NVDA", "FN"), broker=Broker())
    assert [(f["symbol"], f["order_kind"]) for f in facts["fills"]] == [
        ("MSFT", "stop"), ("NVDA", "entry"), ("AMD", "unknown")]
    assert "止损单成交" in dr.REVIEW_PROMPT


@pytest.mark.unit
def test_a_failed_model_call_never_writes_its_text_to_the_log(tmp_path, archive, monkeypatch, caplog):
    import logging

    from pipeline.claude_cli import EnvelopeError

    caplog.set_level(logging.WARNING, logger="pipeline.daily_review")
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))

    def failing(prompt, timeout_s):
        raise EnvelopeError("claude -p returned error result: see evil.com secret")

    text = dr.review_day(cfg, DAY, send=None, runner=failing)
    assert "复盘模型不可用" in text
    assert "model unavailable (EnvelopeError)" in caplog.text and "evil" not in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize(("hsi", "other", "previous"), [
    ([(date(2026, 10, 29), 24000.0)],  # two sessions missing (10-30 and 11-03): never guessed
     [(date(2026, 10, 29), 500.0), (date(2026, 10, 30), 501.0), (date(2026, 11, 3), 505.0), (DAY, 510.0)], 24050.0),
    ([(date(2026, 11, 2), 24000.0)],  # the quote's previous close is implausibly far from the last listed one
     [(date(2026, 11, 2), 500.0), (date(2026, 11, 3), 505.0), (DAY, 510.0)], 30000.0),
    ([(date(2026, 11, 2), 24000.0)],  # no other series of the market: no calendar
     None, 24050.0),
])
def test_a_missed_session_is_never_guessed(hsi, other, previous):
    bars = {"^HSI": hsi, **({"0700.HK": other} if other else {})}
    stats = {}
    out = dr.closes(set(bars), fetch=lambda t: bars[t], day=DAY, now=AFTER_ALL_CLOSES, stats=stats,
                    quote=lambda t: (24100.0, CLOSE_TRADE["^HSI"], previous))
    assert out["^HSI"] == hsi and stats["unfilled"]["^HSI"] == "missed-session"


@pytest.mark.unit
def test_every_rule_in_the_prompt_still_exists_in_the_pipeline():
    from pathlib import Path as _Path

    source = "".join((_Path(__file__).parents[1] / "pipeline" / name).read_text(encoding="utf-8")
                     for name in ("execution_adapter.py", "analysis_runner.py"))
    for code, _text in dr.RULES_IN_EFFECT:
        assert f'"{code}"' in source, code
    assert '"low-reward-risk"' not in source  # retired 2026-11-17: only RULES_WITHOUT_CODE may name it


@pytest.mark.unit
def test_the_review_prompt_lists_the_rules_in_force(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    prompts = []
    dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    assert "当前已生效的交易规则" in prompts[0] and "简报方向为「分歧」时不开新仓" in prompts[0]


@pytest.mark.unit
def test_a_day_without_a_cn_slot_is_a_fact_not_a_gap(tmp_path, monkeypatch):
    """2027-02-08: Lunar New Year in Shanghai and Hong Kong, a session in New York."""
    cfg = config(tmp_path)
    facts = {day: dr.build_facts(cfg, day, prices={}) for day in (date(2027, 2, 8), date(2027, 2, 10))}
    assert facts[date(2027, 2, 8)]["cn"]["no_slot"] == "a mainland and Hong Kong holiday"
    assert "no_slot" not in facts[date(2027, 2, 8)]["us"] and "no_slot" not in facts[date(2027, 2, 10)]["cn"]
    assert "no_slot" in dr.REVIEW_PROMPT and "所在交易所当天休市的股票不采集、不分析" in dr.rules_text({})


@pytest.mark.unit
def test_the_hk_benchmark_is_the_tracker_fund_and_a_missed_session_is_never_guessed():
    assert dr.BENCHMARKS["hk"] == "2800.HK"
    series = [(date(2026, 11, 2), 24000.0)]  # lacks 11-03 and 11-04
    reasons = {}
    out, filled = dr.fill_day_close("2800.HK", series, DAY, AFTER_ALL_CLOSES,
                                    lambda t: (24100.0, CLOSE_TRADE["^HSI"], 24050.0), reasons)
    assert (out, filled, reasons) == (series, False, {"2800.HK": "missed-session"})


@pytest.mark.unit
def test_the_review_reads_split_adjusted_history(monkeypatch):
    import pandas as pd

    from pipeline import daily_bars

    frame = pd.DataFrame({"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": [100.0, 100.5], "Volume": 1.0,
                          "Stock Splits": [0.0, 8.0]},  # Yahoo adjusts Close
                         index=pd.to_datetime(["2026-11-19", "2026-11-20"]))
    monkeypatch.setattr(daily_bars, "_history", lambda ticker, period: frame)
    assert [c for _d, c in dr.closes({"SNDK"})["SNDK"]] == [100.0, 100.5]


@pytest.mark.unit
def test_the_rules_say_when_a_price_move_triggers():
    assert "到下一个时段才触发" in dr.rules_text()


@pytest.mark.unit
def test_the_review_carries_the_influencer_shadow_and_archives_it(tmp_path, archive, monkeypatch):
    from pipeline import influencer_calls

    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    monkeypatch.setattr(influencer_calls, "_fetch", lambda url: "<feed xmlns='http://www.w3.org/2005/Atom'/>")
    store = cfg.state_dir / "influencers" / "victor.jsonl"
    store.parent.mkdir(parents=True)
    store.write_text(json.dumps({"video_id": "v1", "source": "victor", "title": "t", "targets": [],
                                 "published_at": "2026-11-03T20:00:00+00:00"}) + "\n")
    monkeypatch.setattr(dr, "_today_new_york", lambda: DAY)
    prompts = []
    dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    assert '"influencer_shadow"' in prompts[0] and "影子评估" in prompts[0]
    copy = archive / "influencers" / DAY.isoformat() / "victor.jsonl"
    kept = copy.read_text()
    # a later archive of that day never files the store as it is then
    store.write_text(store.read_text() + json.dumps({"video_id": "v2", "title": "t", "targets": [],
                                                     "published_at": "2026-11-05T20:00:00+00:00"}) + "\n")
    monkeypatch.setattr(dr, "_today_new_york", lambda: DAY + timedelta(days=3))
    assert "influencers" not in dr.archive_day(cfg, DAY, prices={})
    assert copy.read_text() == kept
    monkeypatch.setattr(dr, "_today_new_york", lambda: DAY)
    assert dr.archive_day(cfg, DAY, prices={})["influencers"] == 1


@pytest.mark.unit
def test_a_failing_influencer_step_never_costs_the_review(tmp_path, archive, monkeypatch):
    from pipeline import influencer_calls

    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    monkeypatch.setattr(influencer_calls, "shadow_summary", lambda config: (_ for _ in ()).throw(ValueError("x")))
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: review())
    assert "复盘模型不可用" not in text


# ---------------------------------------------------------------------------
# Long-unpriced names and the OHLCV fallback line (specs/daily-review.md)
# ---------------------------------------------------------------------------


def _queue_reads(cfg, day, reads):
    path = cfg.state_dir / "daily_review" / f"{day.isoformat()}.queued.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"facts": {"date": day.isoformat(), "price_reads": reads},
                                "review": None, "text": "t"}), encoding="utf-8")


DEAD = {"failed": 2, "failed_tickers": {"APGE": "no-usable-close", "NUVL": "no-usable-close"}}


@pytest.mark.unit
def test_a_name_unpriced_for_several_reviews_is_not_a_failed_read():
    stats = {"failed": 3, "failed_tickers": {"APGE": "no-usable-close", "NVDA": "no-usable-close",
                                             "LITE": "TimeoutError"}}
    previous = [DEAD, {"failed": 1, "failed_tickers": {"NUVL": "no-usable-close"}, "unpriced_tickers": ["APGE"]},
                DEAD]
    dr.split_unpriced(stats, previous, keep={"NVDA", "SPY"})
    # APGE: dead in all three; NVDA is one of the day's names; LITE failed otherwise
    assert stats == {"failed": 2, "failed_tickers": {"NVDA": "no-usable-close", "LITE": "TimeoutError"},
                     "unpriced_tickers": ["APGE"]}


@pytest.mark.unit
def test_too_few_or_broken_previous_reviews_move_nothing():
    for previous in ([DEAD, DEAD], [DEAD, {}, DEAD],
                     [DEAD, {"failed_tickers": {"APGE": "TimeoutError"}}, DEAD]):
        stats = {"failed": 1, "failed_tickers": {"APGE": "no-usable-close"}}
        dr.split_unpriced(stats, previous, keep=set())
        assert stats["failed"] == 1 and "unpriced_tickers" not in stats


@pytest.mark.unit
def test_previous_reads_are_the_latest_reviews_before_the_day(tmp_path):
    cfg = config(tmp_path)
    for back, reads in ((1, {"failed": 1}), (2, {"failed": 2}), (5, {"failed": 5}), (0, {"failed": 0})):
        _queue_reads(cfg, DAY - timedelta(days=back), reads)
    (cfg.state_dir / "daily_review" / "junk.queued.json").write_text("{")
    assert [r.get("failed") for r in dr._previous_price_reads(cfg, DAY, 3)] == [1, 2, 5]


@pytest.mark.unit
def test_unpriced_names_leave_the_warning_line(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    for back in (1, 2, 3):
        _queue_reads(cfg, DAY - timedelta(days=back), DEAD)

    def dead(tickers, fetch=None, budget_s=0, *, first=(), stats=None, **k):
        stats.update(skipped=0, failed=2, failed_tickers=dict(DEAD["failed_tickers"]))
        return prices_for("NVDA", "FN")

    monkeypatch.setattr(dr, "closes", dead)
    prompts = []
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    assert '"unpriced_tickers": ["APGE", "NUVL"]' in prompts[0] and '"failed": 0' in prompts[0]
    assert "行情读取不完整" not in text


@pytest.mark.unit
def test_the_days_fallback_events_become_a_fact_and_a_line(tmp_path, archive, monkeypatch):
    log = tmp_path / "ohlcv_fallback.jsonl"
    rows = [
        {"symbol": "MSFT", "date": DAY.isoformat(), "outcome": "served", "detail": None},
        {"symbol": "MU", "date": DAY.isoformat(), "outcome": "failed", "detail": "TimeoutError: exceeded 20s"},
        {"ts": "2026-11-04T10:00:00Z", "symbol": "AMD", "date": DAY.isoformat(), "outcome": "failed",
         "detail": "TimeoutError: x"},
        {"ts": "2026-11-04T11:00:00Z", "symbol": "AMD", "date": DAY.isoformat(), "outcome": "served"},  # later run
        {"symbol": "SNDK", "date": DAY.isoformat(), "outcome": "not-newer"},
        {"symbol": "0700.HK", "date": DAY.isoformat(), "outcome": "ineligible"},
        {"symbol": "TSLA", "date": "2026-01-02", "outcome": "failed", "detail": "old"},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
    assert dr.ohlcv_fallback_facts(DAY, str(log)) == {
        "served": ["AMD", "MSFT"], "not_newer": ["SNDK"], "failed": {"MU": "TimeoutError"}}
    assert dr.ohlcv_fallback_facts(DAY, "") is None
    assert dr.ohlcv_fallback_facts(DAY, str(tmp_path / "absent.jsonl")) is None

    cfg = config(tmp_path)
    slot(cfg)
    monkeypatch.setenv(dr.OHLCV_FALLBACK_LOG_ENV, str(log))
    monkeypatch.setattr(dr, "closes", lambda *a, stats=None, **k: prices_for("NVDA", "FN"))
    prompts = []
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    assert '"ohlcv_fallback": {"served": ["AMD", "MSFT"]' in prompts[0]
    assert "⚠️ 行情兜底：Alpaca 补了 AMD、MSFT；补数失败：MU（TimeoutError）" in text


@pytest.mark.unit
def test_a_gate_without_a_verdict_stays_a_fact_when_a_later_read_was_served(tmp_path, archive, monkeypatch):
    def gated(ticker, rule):
        row = entry(ticker, evaluate="warn", trigger="core")
        row["stages"]["pool"] = {"code": "core", "details": {"gate_rule": rule}}
        return row

    cfg = config(tmp_path)
    write_slot(cfg, briefs={}, tickers=[gated("NVDA", "data-gap"), gated("FN", "bollinger-pass"),
                                        gated("MU", "fetch-error"), gated("0700.HK", "data-gap"),
                                        {"ticker": "BAD", "stages": None}])
    log = tmp_path / "events.jsonl"
    log.write_text("\n".join(json.dumps({"ts": f"{DAY}T10:{minute}:00Z", "symbol": "NVDA", "date": DAY.isoformat(),
                                         "outcome": outcome, "detail": "TimeoutError: x"})
                             for minute, outcome in ((31, "failed"), (40, "served"))), encoding="utf-8")
    monkeypatch.setenv(dr.OHLCV_FALLBACK_LOG_ENV, str(log))
    monkeypatch.setattr(dr, "closes", lambda *a, stats=None, **k: prices_for("NVDA", "FN"))
    prompts = []
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    assert '"served": ["NVDA"]' in prompts[0] and '"failed": {}' in prompts[0]
    assert '"gate_unread": {"MU": "fetch-error", "NVDA": "data-gap"}' in prompts[0]
    assert "⚠️ 股票池技术门没有结论（日线没读全）：MU（fetch-error）、NVDA（data-gap）" in text


@pytest.mark.unit
def test_a_day_with_every_gate_verdict_has_no_gate_fact(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)
    assert "gate_unread" not in dr.build_facts(cfg, DAY, prices=prices_for("NVDA", "FN"))["us"]


@pytest.mark.unit
def test_a_failure_after_the_days_last_serve_stays_failed(tmp_path):
    log = tmp_path / "events.jsonl"
    day = DAY.isoformat()
    rows = [
        {"ts": f"{day}T10:00:00Z", "symbol": "MU", "date": day, "outcome": "served"},
        {"ts": f"{day}T14:00:00Z", "symbol": "MU", "date": day, "outcome": "failed", "detail": "TimeoutError: late"},
        {"ts": f"{day}T10:00:00Z", "symbol": "AMD", "date": day, "outcome": "failed", "detail": "TimeoutError: early"},
        {"ts": f"{day}T11:00:00Z", "symbol": "AMD", "date": day, "outcome": "served"},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    facts = dr.ohlcv_fallback_facts(DAY, str(log))
    assert facts["failed"] == {"MU": "TimeoutError"} and facts["served"] == ["AMD", "MU"]


@pytest.mark.unit
def test_a_damaged_byte_in_the_fallback_log_costs_only_its_line(tmp_path):
    log = tmp_path / "events.jsonl"
    good = json.dumps({"ts": "2026-11-04T10:00:00Z", "symbol": "MU", "date": DAY.isoformat(),
                       "outcome": "failed", "detail": "TimeoutError: x"}).encode()
    log.write_bytes(good + b"\n" + b'{"symbol": "\xff\xfe' + b"\n")
    assert dr.ohlcv_fallback_facts(DAY, str(log))["failed"] == {"MU": "TimeoutError"}


@pytest.mark.unit
def test_the_rules_name_the_post_catalyst_exception_only_while_it_is_on():
    from pipeline.analysis_runner import POST_CATALYST_SESSIONS_ENV

    assert "事件后跟踪" not in dr.rules_text({})
    assert "事件后跟踪" not in dr.rules_text({POST_CATALYST_SESSIONS_ENV: "0"})
    assert "事件后跟踪" not in dr.rules_text({POST_CATALYST_SESSIONS_ENV: "junk"})
    on = dr.rules_text({POST_CATALYST_SESSIONS_ENV: "3"})
    assert "催化剂窗口结束后 3 个交易日内" in on and "分数低于 7 不分析" in on


@pytest.mark.unit
def test_a_failure_detail_naming_a_host_reaches_the_review_as_its_class_only(tmp_path):
    from pipeline import research_digest as rd

    log = tmp_path / "events.jsonl"
    rows = [{"ts": "2026-11-04T10:00:00Z", "symbol": "MU", "date": DAY.isoformat(), "outcome": "failed",
             "detail": "ConnectionError: HTTPSConnectionPool(host='data.alpaca.markets', port=443): Max retries"},
            {"ts": "2026-11-04T10:00:00Z", "symbol": "AMD", "date": DAY.isoformat(), "outcome": "failed",
             "detail": "see data.alpaca.markets"}]
    log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    facts = dr.ohlcv_fallback_facts(DAY, str(log))
    assert facts["failed"] == {"AMD": "unknown", "MU": "ConnectionError"}
    assert not rd._DOMAIN.search(json.dumps(facts))
    # The gate and the tape write here too: a name not analysed has no wrong analysis.
    assert "股票池技术门、简报价格表和分析" in dr.REVIEW_PROMPT and "没有分析的股票不要说成分析有误" in dr.REVIEW_PROMPT


@pytest.mark.unit
def test_the_trader_pm_funnel_counts_the_days_scheduled_brief_decisions(tmp_path):
    cfg = config(tmp_path)
    iso = DAY.isoformat()
    paired = decided(cfg, "AAA", "BUY", "Overweight")
    paired["events"] = [{"code": "HOLD", "details": {"arm": "feeds", "run_id": f"{iso}-us-AAA-feeds-1",
                                                     "pm_rating": "Hold"}},
                        {"code": "BUY", "details": paired["details"]}]
    write_decision(cfg, ticker="AAA", arm="feeds", plan=None, date_iso=iso)
    write_decision(cfg, ticker="FFF", arm="feeds", date_iso=iso)
    write_decision(cfg, ticker="GGG", plan=None, date_iso=iso)  # no decide event: its rating is unread
    write_decision(cfg, ticker="III", trigger="manual", date_iso=iso)
    write_decision(cfg, ticker="OLD", date_iso="2026-11-03")
    write_slot(cfg, briefs={}, tickers=[
        entry("AAA", decide=paired),
        entry("BBB", decide=decided(cfg, "BBB", "BUY", "Buy", plan={**BUY_PLAN, "action": "HOLD"})),
        entry("CCC", decide=decided(cfg, "CCC", "HOLD", "Hold")),  # the Trader's plan says BUY
        entry("DDD", decide=decided(cfg, "DDD", "BUY", "Overweight", plan_valid=False)),
        entry("EEE", decide=decided(cfg, "EEE", "ERROR", None, plan=None)),
        entry("FFF", decide=stage("BUY", arm="feeds", pm_rating="Buy", run_id=f"{iso}-us-FFF-feeds-1")),
        entry("HHH", decide=stage("ERROR", arm="brief", run_id=None)),  # its ledger append failed
        {"ticker": "JUNK", "stages": {"decide": {"code": "BUY", "details": 1, "events": 3}}}])
    funnel = dr.trader_pm_funnel(cfg, DAY)
    assert funnel == {"n": 6, "rm_buy": None, "pm_buy": 3, "trader_buy": 3, "both_buy_valid": 1, "mismatch": 2,
                      "plan_invalid": 1, "errors": 1, "incomplete": 1, "pm_skipped": 0, "unlinked": 1, "feeds_only": 1}
    text = dr.render(DAY, {"date": iso, "trader_pm_funnel": funnel}, None)
    assert ("今日 Trader/PM（美股定时简报组 6 只）：PM 看多 3｜Trader BUY 3｜双方 BUY 且计划有效 1（未过闸门）｜不一致 2"
            "｜计划无效 1｜出错 1｜记录不全 2；另有仅 feeds 组 1 只") in text
    path = cfg.ledger_dir / "decisions.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[0]["decided_at"] = "2026-11-05T13:00:00Z"  # AAA decided after the day
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert dr.trader_pm_funnel(cfg, DAY)["both_buy_valid"] == 0


@pytest.mark.unit
def test_a_run_that_ended_at_the_trader_is_no_missing_rating(tmp_path):
    """llm-cost R16: nothing held and a Trader HOLD, so no PM ran by design."""
    cfg = config(tmp_path)
    hold = {**BUY_PLAN, "action": "HOLD"}

    def ended(ticker, research):
        decide = decided(cfg, ticker, "HOLD", None, plan=hold)
        decide["details"].update(pm_skipped=True, rm_rating=research)
        return entry(ticker, decide=decide)

    full = decided(cfg, "CCC", "BUY", "Overweight")
    full["details"].update(pm_skipped=False, rm_rating="Buy")
    write_slot(cfg, briefs={}, tickers=[ended("AAA", "Overweight"), ended("BBB", "Underweight"),
                                        entry("CCC", decide=full)])
    funnel = dr.trader_pm_funnel(cfg, DAY)
    assert (funnel["n"], funnel["rm_buy"], funnel["pm_buy"], funnel["pm_skipped"]) == (3, 2, 1, 2)
    assert (funnel["incomplete"], funnel["mismatch"], funnel["both_buy_valid"]) == (0, 0, 1)
    text = dr.render(DAY, {"date": DAY.isoformat(), "trader_pm_funnel": funnel}, None)
    assert "（美股定时简报组 3 只）：研究经理看多 2｜PM 看多 1｜" in text and "｜空仓且不进场，未跑 PM 2" in text
    rows = {row["ticker"]: (row["rm_rating"], row["pm_rating"]) for row in dr._names(cfg, "us", DAY)}
    assert rows == {"AAA": ("Overweight", None), "BBB": ("Underweight", None), "CCC": ("Buy", "Overweight")}
    prices = {"SPY": [(DAY - timedelta(days=1), 100.0), (DAY, 100.0)]}
    prices.update({t: [(DAY - timedelta(days=1), 100.0), (DAY, 100.0 + x)] for t, x in (("AAA", 3), ("BBB", -2), ("CCC", 1))})
    one = dr._scoreboard(cfg, DAY, prices)["horizons"]["1d"]
    assert {k: v["mean_excess_pct"] for k, v in one["rm_rating"].items()} == {"Buy": 1.0, "Overweight": 3.0, "Underweight": -2.0}
    assert set(one["pm_rating"]) == {"Overweight"}


def _trade(cfg, ticker, pnl, *, closed=True, dry_run=False, filled_at="2026-11-02T15:00:00Z",
           settled_at="2026-11-04T10:00:00Z"):
    """An entry of 10 shares at 100 with its filled target leg, and the run's outcome."""
    entry_id = f"2026-11-02-us-{ticker}-entry"
    base = {"run_id": f"2026-11-02-us-{ticker}-brief-1", "session": "us", "ticker": ticker, "dry_run": dry_run}
    orders = [{**base, "kind": "submitted", "client_order_id": entry_id, "written_at": "2026-11-02T14:45:00Z"},
              {**base, "kind": "refresh", "client_order_id": entry_id, "written_at": filled_at,
               "broker_status": "filled", "filled_avg_price": 100.0, "filled_qty": 10},
              {**base, "kind": "refresh", "client_order_id": f"{entry_id}-target", "broker_status": "filled",
               "written_at": "2026-11-03T15:00:00Z", "filled_avg_price": 500.0, "filled_qty": 10}]
    for name, rows in (("orders", orders), ("outcomes", [{"run_id": base["run_id"], "settled_at": settled_at,
                                                          "paper": {"realized_pnl": pnl, "closed": closed}}])):
        cfg.ledger_dir.mkdir(parents=True, exist_ok=True)
        with open(cfg.ledger_dir / f"{name}.jsonl", "a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(r) + "\n" for r in rows)


@pytest.mark.unit
def test_closed_paper_trades_are_counted_once_on_their_own_entry(tmp_path):
    cfg = config(tmp_path)
    _trade(cfg, "WIN", 20.0, closed=False, settled_at="2026-11-03T10:00:00Z")
    _trade(cfg, "WIN", 100.0)  # the same run, settled again: one trade
    _trade(cfg, "LOSS", -30.0)
    _trade(cfg, "HELD", 5.0, closed=False)
    _trade(cfg, "LATER", 100.0, settled_at="2026-11-05T10:00:00Z")  # settled after the day
    _trade(cfg, "DRY", 50.0, dry_run=True)
    _trade(cfg, "EARLY", 50.0, filled_at="2026-11-02T13:00:00Z")  # a fill row before its own submission
    _trade(cfg, "FUTURE", 50.0, filled_at="2026-11-05T15:00:00Z")  # a fill row after the day
    facts = dr.closed_paper(cfg, DAY)
    assert facts == {"n": 2, "wins": 1, "win_rate_pct": 50.0, "mean_win_pct": 10.0, "mean_return_pct": 3.5,
                     "excluded": 3}
    text = dr.render(DAY, {"date": DAY.isoformat(), "closed_paper": facts}, None)
    assert "已平仓纸面交易：2 笔｜毛胜率 50.0%（1/2）｜盈利单平均 +10.00%｜全部平均 +3.50%" in text
    assert "3 笔缺入场成交，未计入" in text
    assert dr.closed_paper(cfg, DAY + timedelta(days=1))["n"] == 4  # LATER and FUTURE are known the next day


@pytest.mark.unit
@pytest.mark.parametrize("sell_first", [False, True])
def test_a_same_day_buy_and_its_forced_sell_are_one_closed_trade(tmp_path, sell_first):
    """Brief-1 buys, a forced brief-2 sells the same day: settle gives both runs
    the same closed paper; the trade is the run's that submitted the entry."""
    from pipeline import settle
    from pipeline.execution_adapter import load_decision_records

    cfg = config(tmp_path)
    iso = "2026-11-02"
    for n, plan in ((1, BUY_PLAN), (2, SELL_PLAN)):
        write_decision(cfg, ticker="AAA", n=n, plan=plan, date_iso=iso)
    base = {"session": "us", "ticker": "AAA", "dry_run": False}
    entry_row = {**base, "run_id": f"{iso}-us-AAA-brief-1", "client_order_id": f"{iso}-us-AAA-entry"}
    close_row = {**base, "run_id": f"{iso}-us-AAA-brief-2", "client_order_id": f"{iso}-us-AAA-close-1"}
    fill = {"kind": "refresh", "broker_status": "filled", "filled_qty": 10}
    entry_fill = {**entry_row, **fill, "written_at": f"{iso}T15:00:00Z", "filled_avg_price": 100.0}
    orders = [{**entry_row, "kind": "submitted", "written_at": f"{iso}T14:45:00Z"}, entry_fill,
              {**close_row, "kind": "submitted", "written_at": f"{iso}T17:00:00Z"},
              {**close_row, **fill, "written_at": f"{iso}T17:05:00Z", "filled_avg_price": 110.0}]
    papers = [settle.compute_paper(record, orders) for record in load_decision_records(cfg.ledger_dir)]
    assert len(papers) == 2 and papers[0] == papers[1]
    assert papers[0].closed and papers[0].realized_pnl == pytest.approx(100.0)
    buy, sell = ({"run_id": f"{iso}-us-AAA-brief-{n}", "settled_at": "2026-11-03T10:00:00Z",
                  "paper": paper.model_dump(mode="json")} for n, paper in enumerate(papers, 1))

    def closed(outcome_rows, order_rows):
        for name, rows in (("outcomes", outcome_rows), ("orders", order_rows)):
            (cfg.ledger_dir / f"{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        facts = dr.closed_paper(cfg, DAY)
        return facts["n"], facts["mean_return_pct"], facts["excluded"]

    both = [sell, buy] if sell_first else [buy, sell]
    assert closed(both, orders) == (1, 10.0, 0)
    # Truly missing stays reported, once per entry: the entry's fill, its
    # owner's outcome (the rerun's copy is never counted in its place), or any
    # live entry at all.
    assert closed(both, [row for row in orders if row is not entry_fill]) == (0, None, 1)
    assert closed([sell], orders) == (0, None, 1)
    assert closed(both, orders[2:]) == (0, None, 1)


@pytest.mark.unit
def test_no_closed_trade_is_not_a_zero_win_rate(tmp_path):
    cfg = config(tmp_path)

    def line():
        facts = {"date": DAY.isoformat(), "closed_paper": dr.closed_paper(cfg, DAY)}
        return next(x for x in dr.render(DAY, facts, None).splitlines() if x.startswith("已平仓纸面交易"))

    assert dr.closed_paper(cfg, DAY) is None and line().endswith("台账没有读到")
    _trade(cfg, "HELD", 5.0, closed=False)
    assert dr.closed_paper(cfg, DAY) == {"n": 0, "wins": 0, "win_rate_pct": None, "mean_win_pct": None,
                                         "mean_return_pct": None, "excluded": 0}
    assert "暂无可统计的交易（不是胜率 0）" in line()
    _trade(cfg, "LOSS", -30.0)
    assert dr.closed_paper(cfg, DAY)["win_rate_pct"] == 0.0 and "毛胜率 0.0%（0/1）｜无盈利单" in line()


@pytest.mark.unit
def test_the_closed_trades_line_is_stated_as_of_the_latest_settlement(tmp_path):
    """A trade that exits today is settled by the next slot: the review of its
    own day neither counts it nor reads as if nothing had closed."""
    cfg = config(tmp_path)
    note = "截至最近一次结算，今天的平仓可能尚未计入"

    def line():
        facts = {"date": DAY.isoformat(), "closed_paper": dr.closed_paper(cfg, DAY)}
        return next(x for x in dr.render(DAY, facts, None).splitlines() if x.startswith("已平仓纸面交易"))

    _trade(cfg, "EXIT", 100.0, closed=False)  # this morning's settlement: still open
    _trade(cfg, "EXIT", 100.0, settled_at="2026-11-05T10:00:00Z")  # its exit, settled the next morning
    assert dr.closed_paper(cfg, DAY)["n"] == 0
    assert "暂无可统计的交易（不是胜率 0）" in line() and line().endswith(note)
    _trade(cfg, "WIN", 100.0)
    assert "：1 笔｜" in line() and line().endswith(note)
    assert dr.closed_paper(cfg, DAY + timedelta(days=1))["n"] == 2


@pytest.mark.unit
def test_the_prompt_keeps_direction_funnel_and_trades_apart(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    _trade(cfg, "WIN", 100.0)
    monkeypatch.setattr(dr, "closes", lambda tickers, fetch=None, **k: prices_for("NVDA", "FN"))
    prompts = []
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    start = prompts[0].index('{"date"')
    rules, facts = prompts[0][:start], json.loads(prompts[0][start:])
    assert facts["closed_paper"]["n"] == 1 and facts["trader_pm_funnel"]["both_buy_valid"] == 1
    assert "never trade profit" in facts["scoreboard"]["definition"]
    assert "截至今天已平仓" not in rules
    for rule in ("scoreboard 只衡量方向判断", "n 为 0 表示还没有数据，不是胜率 0",
                 "closed_paper 是截至最近一次结算记为已平仓的纸面交易，不是截至今天收盘",
                 "可能不在其中（n 为 0 时也一样）",
                 "positions 为空列表表示当前空仓：这时不要提出只影响持仓提醒的优化"):
        assert rule in rules
    assert "今日 Trader/PM（美股定时简报组 1 只）" in text and "已平仓纸面交易：1 笔" in text


# ---------------------------------------------------------------------------
# The US benchmark's read (R2, 2026-12-22: Yahoo's empty SPY history of 12-17)
# ---------------------------------------------------------------------------


def spy_bars(end=DAY, n=30, first=600.0):
    """``n`` weekday sessions (no holiday) ending at ``end``, closes rising by 1."""
    days, d = [], end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return [(d, first + i) for i, d in enumerate(reversed(days))]


def down(ticker):
    raise RuntimeError("yahoo down")


@pytest.mark.unit
def test_the_benchmark_problems():
    bars = spy_bars()  # ..., 10-29, 10-30, 11-02, 11-03, 11-04 (DAY)

    def problem(series, **kw):
        return dr.benchmark_problem(series, DAY, AFTER_ALL_CLOSES, **kw)

    assert problem(bars) is None
    assert problem([]) == "no-usable-close"
    assert problem([*bars[:10], (bars[10][0], None), *bars[11:]]) == f"gap:{bars[10][0].isoformat()}"
    assert problem([*bars[:10], *bars[11:]]) == f"gap:{bars[10][0].isoformat()}"  # one omitted session
    assert problem([*bars[:10], *bars[11:]], closed={bars[10][0]}) is None  # a confirmed one-off closure
    assert problem([(DAY, 1.0)]) == "no-prior-close"
    assert problem([bar for bar in bars if bar[0] != date(2026, 11, 3)]) == "gap:2026-11-03"  # election day trades
    assert problem(bars[-3:]) is None and problem(bars[-3:], need_history=True) == "short:2026-11-02"
    assert problem(bars[:-3]) == "stale:2026-10-30"  # the day not listed, the series ends before 11-03
    assert problem(bars[:-1]) == "day-missing" and problem(bars[:-1], need_day=False) is None
    not_yet = datetime(2026, 11, 4, 21, 15, tzinfo=timezone.utc)  # 16:15 New York: the day is not due
    assert dr.benchmark_problem(bars[:-1], DAY, not_yet) is None


@pytest.mark.unit
def test_an_unusable_spy_read_is_read_again_once_within_the_budget(monkeypatch):
    pauses, reads = [], []
    monkeypatch.setattr(dr, "_sleep", pauses.append)
    answers = [[], spy_bars()]

    def fetch(ticker):
        reads.append(ticker)
        return answers.pop(0)

    stats = {}
    out = dr.closes({"SPY"}, fetch=fetch, day=DAY, now=AFTER_ALL_CLOSES, stats=stats)
    assert reads == ["SPY", "SPY"] and pauses == [dr.BENCHMARK_RETRY_PAUSE_S] and out["SPY"] == spy_bars()
    assert stats["benchmark"]["SPY"] == {"source": "yahoo", "adjustment": "split", "yahoo_attempts": 2,
                                         "through": DAY.isoformat(), "problem": None, "not_used": {}}
    assert dr.benchmark_line("SPY", stats["benchmark"]["SPY"]).startswith("ℹ️ 基准 SPY 行情来自Yahoo（第 2 次读取）")
    reads.clear()
    answers[:] = [[], spy_bars()]
    stats = {}
    out = dr.closes({"SPY"}, fetch=fetch, day=DAY, now=AFTER_ALL_CLOSES, stats=stats, budget_s=1.0)
    assert reads == ["SPY"] and out == {}  # no room for the pause: never past the shared budget
    assert stats["failed_tickers"] == {"SPY": "no-usable-close"} and stats["benchmark"]["SPY"]["source"] is None


@pytest.mark.unit
def test_spy_falls_back_to_alpacas_split_only_closes(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_OHLCV_FALLBACK", "alpaca")
    asked = []

    def secondary(ticker, start, now):
        asked.append((ticker, start))
        return spy_bars()

    def fetch(ticker):
        if ticker == "SPY":
            raise ConnectionError("yahoo down")
        return [(date(2026, 11, 3), 100.0), (DAY, 102.0)]

    stats = {}
    out = dr.closes({"SPY", "NVDA"}, fetch=fetch, first=["SPY"], day=DAY, now=AFTER_ALL_CLOSES, stats=stats,
                    secondary=secondary)
    # NVDA's two closes lack sessions SPY traded: Alpaca is asked for it too.
    assert asked == [(t, DAY - timedelta(days=dr.BENCHMARK_HISTORY_DAYS)) for t in ("SPY", "NVDA")]
    assert out["SPY"] == spy_bars() and stats["failed_tickers"] == {}
    read = stats["benchmark"]["SPY"]
    assert (read["source"], read["yahoo_attempts"], read["not_used"]) == ("alpaca", 2, {"yahoo": "ConnectionError"})
    assert dr.forward_excess(out, "NVDA", "us", DAY, 1) is not None  # the day's excess is back
    line = dr.benchmark_line("SPY", read)
    assert line.startswith("⚠️ 基准 SPY 行情来自Alpaca SIP 日线（仅拆股调整") and "yahoo（ConnectionError）" in line


@pytest.mark.unit
def test_the_review_asks_alpaca_for_split_only_bars(monkeypatch):
    from types import SimpleNamespace

    from tradingagents.dataflows import alpaca_bars

    monkeypatch.setenv("ALPACA_API_KEY_ID", "k")
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "s")
    seen = {}
    bar = SimpleNamespace(timestamp=datetime(2026, 11, 4, 5, 0, tzinfo=timezone.utc),  # New York midnight
                          open=1.0, high=1.0, low=1.0, close=680.5, volume=1.0)

    class Client:
        def get_stock_bars(self, request):
            seen["request"] = request
            return SimpleNamespace(data={"SPY": [bar]})

    monkeypatch.setattr(alpaca_bars, "_bars_client", lambda key, secret: Client())
    assert dr._alpaca_split_closes("SPY", date(2026, 8, 21), AFTER_ALL_CLOSES) == [(DAY, 680.5)]
    assert seen["request"].adjustment.value == "split" and seen["request"].feed.value == "sip"


@pytest.mark.unit
def test_without_alpaca_keys_or_a_cache_spy_fails_as_before(tmp_path):
    from tradingagents.dataflows.errors import VendorNotConfiguredError

    def no_keys(ticker, start, now):
        raise VendorNotConfiguredError("Alpaca keys are not set")

    stats = {}
    out = dr.closes({"SPY"}, fetch=down, day=DAY, now=AFTER_ALL_CLOSES, stats=stats, secondary=no_keys,
                    benchmark_cache=tmp_path / "benchmark")
    assert out == {} and stats["failed_tickers"] == {"SPY": "RuntimeError"}
    read = stats["benchmark"]["SPY"]
    assert read["source"] is None and read["not_used"] == {"yahoo": "RuntimeError", "alpaca": "no-keys",
                                                           "cache": "missing"}
    assert dr.benchmark_line("SPY", read).startswith("⚠️ 基准 SPY 所有来源都不可用：yahoo（RuntimeError）")
    assert not (tmp_path / "benchmark").exists()  # nothing read, nothing cached


@pytest.mark.unit
def test_the_cache_of_the_last_complete_read_serves_spy_when_every_source_fails(tmp_path):
    cache, prev = tmp_path / "benchmark", date(2026, 11, 3)
    dr.closes({"SPY"}, fetch=lambda t: spy_bars(end=prev), day=prev, now=AFTER_ALL_CLOSES, benchmark_cache=cache)
    saved = json.loads((cache / "SPY.json").read_text(encoding="utf-8"))
    last = spy_bars(end=prev)[-1][1]
    assert saved["adjustment"] == "split" and saved["source"] == "yahoo" and saved["bars"][-1] == [prev.isoformat(), last]
    stats = {}
    out = dr.closes({"SPY"}, fetch=down, day=DAY, now=AFTER_ALL_CLOSES, stats=stats, benchmark_cache=cache,
                    quote=lambda t: (last * 1.01, CLOSE_TRADE["SPY"], last))
    assert out["SPY"][:-1] == spy_bars(end=prev) and dr.day_change(out["SPY"], DAY) == pytest.approx(1.0)
    read = stats["benchmark"]["SPY"]
    assert (read["source"], read["through"], read["problem"]) == ("cache", DAY.isoformat(), None)
    assert read["cached_at"] == saved["written_at"] and stats["quote_filled_tickers"] == ["SPY"]
    assert json.loads((cache / "SPY.json").read_text(encoding="utf-8")) == saved  # a cache read never rewrites it
    # The quote's previous close is not the cache's last: never a move across a missed session.
    stats = {}
    out = dr.closes({"SPY"}, fetch=down, day=DAY, now=AFTER_ALL_CLOSES, stats=stats, benchmark_cache=cache,
                    quote=lambda t: (last * 1.01, CLOSE_TRADE["SPY"], last * 1.02))
    assert out["SPY"] == spy_bars(end=prev) and dr.day_change(out["SPY"], DAY) is None
    assert stats["benchmark"]["SPY"]["problem"] == "day-missing" and stats["unfilled"] == {"SPY": "missed-session"}
    # The history before the cache's end still feeds the scoreboard.
    names = {"NVDA": [(d, 100.0 + i) for i, (d, _c) in enumerate(spy_bars(end=prev))]}
    assert dr.forward_excess({**out, **names}, "NVDA", "us", date(2026, 10, 30), 2) is not None


@pytest.mark.unit
def test_a_running_or_future_session_is_never_a_benchmark_close():
    during = datetime(2026, 11, 4, 20, 0, tzinfo=timezone.utc)  # 15:00 New York: the session still runs
    bars = [*spy_bars(end=date(2026, 11, 3)), (DAY, 650.0), (date(2026, 11, 5), 651.0)]
    stats = {}
    out = dr.closes({"SPY"}, fetch=lambda t: bars, day=DAY, now=during, stats=stats)
    assert out["SPY"] == spy_bars(end=date(2026, 11, 3)) and stats["unfilled"] == {"SPY": "before-close"}
    assert "benchmark" not in stats  # before the close the day is not due: nothing degraded


@pytest.mark.unit
def test_a_gap_falls_back_and_thanksgiving_does_not():
    bars = spy_bars()
    gapped = [(d, float("nan") if i == len(bars) - 5 else c) for i, (d, c) in enumerate(bars)]
    reads = []
    stats = {}
    out = dr.closes({"SPY"}, fetch=lambda t: reads.append(t) or gapped, day=DAY, now=AFTER_ALL_CLOSES, stats=stats,
                    secondary=lambda ticker, start, now: bars)
    assert len(reads) == 2 and out["SPY"] == bars  # never a mix of the two series
    assert stats["benchmark"]["SPY"]["not_used"] == {"yahoo": f"gap:{bars[-5][0].isoformat()}"}
    friday = date(2026, 11, 27)
    holiday = [bar for bar in spy_bars(end=friday) if bar[0] != date(2026, 11, 26)]  # Thanksgiving
    reads.clear()
    stats = {}
    out = dr.closes({"SPY"}, fetch=lambda t: reads.append(t) or holiday, day=friday, stats=stats,
                    now=datetime(2026, 11, 27, 22, tzinfo=timezone.utc),
                    secondary=lambda *a: pytest.fail("Thanksgiving is no problem"))
    assert reads == ["SPY"] and "benchmark" not in stats and out["SPY"] == holiday
    assert dr.day_change(out["SPY"], friday) is not None  # Wednesday to Friday is one session


# A Yahoo read that omits a session's row, or most of the history, without
# any NaN to show it: 43 real sessions ending Thursday 2026-12-17.
DEC_17, DEC_16 = date(2026, 12, 17), date(2026, 12, 16)
DEC_NOW = datetime(2026, 12, 17, 22, 30, tzinfo=timezone.utc)  # 17:30 New York


def december():
    """43 sessions to 12-17 (Thanksgiving out); 12-16 → 12-17 is +3.30 %,
    12-15 → 12-17 +4.44 %."""
    bars = [bar for bar in spy_bars(end=DEC_17, n=44) if bar[0] != date(2026, 11, 26)]
    last = 700.0
    return [*bars[:-3], (date(2026, 12, 15), last / 1.0444), (DEC_16, last / 1.033), (DEC_17, last)]


def read_december(yahoo, **k):
    stats = {}
    k.setdefault("quote", lambda t: pytest.fail("the day is listed"))
    out = dr.closes({"SPY"}, fetch=lambda t: yahoo, day=DEC_17, now=DEC_NOW, stats=stats, **k)
    return out.get("SPY"), (stats.get("benchmark") or {}).get("SPY")


def without(bars, *days):
    return [bar for bar in bars if bar[0] not in days]


@pytest.mark.unit
def test_an_omitted_session_is_never_a_two_session_move(tmp_path):
    full, omitted = december(), without(december(), DEC_16)
    assert len(full) == 43
    series, read = read_december(omitted, secondary=lambda *a: full)
    assert series == full and dr.day_change(series, DEC_17) == pytest.approx(3.30)
    assert (read["source"], read["not_used"]) == ("alpaca", {"yahoo": "gap:2026-12-16"})
    cache = tmp_path / "benchmark"
    dr._write_benchmark_cache(cache / "SPY.json", "SPY", full, "yahoo", DEC_NOW)
    saved = (cache / "SPY.json").read_text(encoding="utf-8")
    series, read = read_december(omitted, benchmark_cache=cache)
    assert read["source"] == "cache" and dr.day_change(series, DEC_17) == pytest.approx(3.30)
    assert (cache / "SPY.json").read_text(encoding="utf-8") == saved  # the partial read erased nothing
    # No other source: the omitted session is an explicit empty slot.
    series, read = read_december(omitted, benchmark_cache=tmp_path / "empty")
    assert (DEC_16, None) in series and len(series) == 43 and dr.day_change(series, DEC_17) is None
    assert (read["source"], read["problem"]) == ("yahoo", "gap:2026-12-16")
    assert not (tmp_path / "empty").exists()
    names = {"NVDA": [(d, 100.0 + i) for i, (d, _c) in enumerate(full)]}
    prices = {"SPY": series, **names}
    assert dr.forward_excess(prices, "NVDA", "us", DEC_16, 2) is not None  # two sessions, not one
    assert dr.forward_excess(prices, "NVDA", "us", DEC_16, 1) is None
    prices["NVDA"] = without(names["NVDA"], DEC_16)  # a name with the same row omitted never jumps it either
    assert dr.name_change(prices, "NVDA", "us", DEC_17) is None


@pytest.mark.unit
def test_alpaca_is_skipped_when_its_worst_case_would_overrun_the_budget(tmp_path):
    full, path, clock = december(), tmp_path / "SPY.json", [0.0]
    dr._write_benchmark_cache(path, "SPY", full, "yahoo", DEC_NOW)

    def slow_yahoo(ticker):
        clock[0] = 235.0  # five seconds left: no overrun yet, too little for Alpaca
        return without(full, DEC_16)

    got = dr._read_benchmark("SPY", slow_yahoo, DEC_17, DEC_NOW, quote=lambda t: pytest.fail("the day is listed"),
                             deadline=240.0, monotonic=lambda: clock[0], cache_path=path,
                             secondary=lambda *a: pytest.fail("Alpaca could overrun the budget"))
    assert got["series"] == full and got["provenance"]["source"] == "cache"
    assert got["provenance"]["not_used"] == {"yahoo": "gap:2026-12-16", "alpaca": "budget"}


@pytest.mark.unit
def test_a_quote_fill_never_hides_an_omitted_session():
    bars = without(december(), DEC_16, DEC_17)
    flat = bars[-1][1]  # 12-16 closed where 12-15 did: the quote's previous close matches the wrong session
    series, read = read_december(bars, quote=lambda t: (700.0, datetime(2026, 12, 17, 21, tzinfo=timezone.utc), flat))
    assert series[-2:] == [(DEC_16, None), (DEC_17, 700.0)] and dr.day_change(series, DEC_17) is None
    assert read["problem"] == "gap:2026-12-16"


@pytest.mark.unit
def test_a_degenerate_read_never_replaces_the_scoreboards_history(tmp_path):
    full = december()
    series, read = read_december(full[-2:], secondary=lambda *a: full)
    assert series == full and read["not_used"] == {"yahoo": "short:2026-12-16"}
    cache = tmp_path / "benchmark"
    dr._write_benchmark_cache(cache / "SPY.json", "SPY", full, "yahoo", DEC_NOW)
    saved = (cache / "SPY.json").read_text(encoding="utf-8")
    series, read = read_december(full[-2:], benchmark_cache=cache)
    assert series == full and read["source"] == "cache"
    assert (cache / "SPY.json").read_text(encoding="utf-8") == saved
    # A small injected fixture with nothing longer to turn to still serves, and is never cached.
    series, read = read_december(full[-2:], benchmark_cache=tmp_path / "none")
    assert series == full[-2:] and read is None and not (tmp_path / "none").exists()
    # An older read whose closes disagree never erases the cache's newer bars.
    dr._write_benchmark_cache(cache / "SPY.json", "SPY", [(d, c / 2) for d, c in full[:-5]], "alpaca", DEC_NOW)
    assert (cache / "SPY.json").read_text(encoding="utf-8") == saved


@pytest.mark.unit
def test_a_one_off_closure_needs_two_sources_and_no_trading_evidence(tmp_path):
    full, omitted = december(), without(december(), DEC_16)
    series, read = read_december(omitted, secondary=lambda *a: omitted)
    assert series == omitted and read["problem"] is None  # both omit it, nothing shows it traded: closed
    assert dr.day_change(series, DEC_17) == pytest.approx(4.44)
    nan_row = [(d, float("nan") if d == DEC_16 else c) for d, c in full]
    series, read = read_december(nan_row, secondary=lambda *a: omitted)
    assert read["problem"] == "gap:2026-12-16" and dr.day_change(series, DEC_17) is None  # listed: it traded
    dr._write_benchmark_cache(tmp_path / "SPY.json", "SPY", full[:-1], "yahoo", DEC_NOW)
    series, read = read_december(omitted, secondary=lambda *a: omitted, benchmark_cache=tmp_path,
                                 quote=lambda t: (700.0, datetime(2026, 12, 17, 21, tzinfo=timezone.utc), full[-2][1]))
    assert read["source"] == "cache" and dr.day_change(series, DEC_17) == pytest.approx(3.30)  # the cache saw it trade


@pytest.mark.unit
def test_a_date_listed_twice_with_two_prices_is_no_close():
    full = december()
    assert dr._final_closes([*full, full[-1]], DEC_NOW) == full
    assert dr._final_closes([*full, (DEC_17, float("nan"))], DEC_NOW) == full
    assert dr._final_closes([*full, (DEC_17, 650.0)], DEC_NOW) == [*full[:-1], (DEC_17, None)]


@pytest.mark.unit
def test_an_older_days_review_never_looks_past_its_day(tmp_path):
    cfg = config(tmp_path)
    slot(cfg)
    later = spy_bars(end=date(2026, 11, 10), n=40)
    prices = dr.history_prices(cfg, DAY, fetch=lambda t: later)
    assert all(series[-1][0] == DAY for series in prices.values())
    board = dr.build_facts(cfg, DAY, prices=prices)["scoreboard"]["horizons"]
    assert board["1d"]["decision"] and not board["3d"]["decision"] and not board["5d"]["decision"]


@pytest.mark.unit
def test_the_cache_merges_only_agreeing_bars_and_refuses_other_adjustments_or_old_ones(tmp_path):
    path = tmp_path / "SPY.json"
    old = spy_bars(end=date(2026, 10, 30), n=20)  # ... 10-29 618, 10-30 619
    dr._write_benchmark_cache(path, "SPY", old, "yahoo", AFTER_ALL_CLOSES)
    newer = spy_bars(end=DAY, n=5, first=618.0)  # 10-29 618, 10-30 619, 11-02 .. 11-04: agrees
    dr._write_benchmark_cache(path, "SPY", [*newer, (date(2026, 11, 5), None)], "alpaca", AFTER_ALL_CLOSES)
    bars, _written, why = dr._load_benchmark_cache(path, "SPY")
    assert why is None and len(bars) == 23 and bars[0] == old[0] and bars[-1] == (DAY, 622.0)
    split = [(d, c / 2) for d, c in newer]  # every earlier close moved: replaced, never mixed
    dr._write_benchmark_cache(path, "SPY", split, "yahoo", AFTER_ALL_CLOSES)
    assert dr._load_benchmark_cache(path, "SPY")[0] == split
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**data, "adjustment": "all"}), encoding="utf-8")
    assert dr._load_benchmark_cache(path, "SPY") == (None, "", "invalid")
    assert dr._load_benchmark_cache(path, "QQQ")[2] == "invalid"
    stale = tmp_path / "stale"
    dr._write_benchmark_cache(stale / "SPY.json", "SPY", spy_bars(end=date(2026, 10, 20)), "yahoo", AFTER_ALL_CLOSES)
    stats = {}
    dr.closes({"SPY"}, fetch=lambda t: [], day=DAY, now=AFTER_ALL_CLOSES, stats=stats, benchmark_cache=stale)
    assert stats["benchmark"]["SPY"]["not_used"]["cache"] == "stale:2026-10-20"


@pytest.mark.unit
@pytest.mark.parametrize(("switch", "names"), [("off", []), ("alpaca", ["FN", "NVDA"])])
def test_only_the_default_read_asks_alpaca_and_it_fills_the_cache(tmp_path, monkeypatch, switch, names):
    monkeypatch.setenv("TRADINGAGENTS_OHLCV_FALLBACK", switch)  # the names' switch; SPY's read has none
    cfg = config(tmp_path)
    slot(cfg)
    asked = []
    monkeypatch.setattr(dr, "_alpaca_split_closes", lambda t, start, now: asked.append(t) or spy_bars())
    stats = {}
    prices = dr.history_prices(cfg, DAY, stats=stats)  # Yahoo is offline in tests
    assert asked == ["SPY", *names] and prices["SPY"] == spy_bars()
    assert stats["benchmark"]["SPY"]["source"] == "alpaca" and stats.get("alpaca_tickers", []) == names
    assert json.loads((dr.benchmark_cache_dir(cfg) / "SPY.json").read_text(encoding="utf-8"))["source"] == "alpaca"
    asked.clear()
    stats = {}
    dr.history_prices(cfg, DAY, fetch=lambda t: [], stats=stats)
    assert asked == [] and stats["benchmark"]["SPY"]["source"] == "cache"  # an injected fetch never asks Alpaca


@pytest.fixture
def yahoo_and_alpaca(monkeypatch):
    """``closes`` for SPY (complete at Yahoo) and ``names`` (ticker -> its
    Yahoo bars, or the error its read raises) with the names' second source
    switched on: (closes, stats, asked)."""
    monkeypatch.setenv("TRADINGAGENTS_OHLCV_FALLBACK", "alpaca")
    return _yahoo_and_alpaca


def _no_quote(ticker):
    raise ConnectionError("no quote")


def _yahoo_and_alpaca(names, secondary, quote=_no_quote, **options):
    asked, stats = [], {}

    def fetch(ticker):
        bars = spy_bars() if ticker == "SPY" else names[ticker]
        if isinstance(bars, Exception):
            raise bars
        return bars

    def second(ticker, start, now):
        asked.append(ticker)
        return secondary(ticker) if callable(secondary) else secondary

    out = dr.closes({"SPY", *names}, fetch=fetch, first=["SPY", *names], day=DAY, now=AFTER_ALL_CLOSES, stats=stats,
                    secondary=second, quote=quote, **options)
    return out, stats, asked


@pytest.mark.unit
def test_a_day_close_alpaca_lacks_too_is_filled_from_the_quote_or_named(yahoo_and_alpaca):
    late = spy_bars()[:-1]
    names = {"MU": ConnectionError("down"), "AMD": [(d, c) for d, c in late if d != late[-3][0]]}
    out, stats, _asked = yahoo_and_alpaca(names, late)
    assert out["MU"] == out["AMD"] == late and stats["alpaca_tickers"] == ["AMD", "MU"]
    assert stats["unfilled"] == dict.fromkeys(("AMD", "MU"), "quote-error:ConnectionError")
    assert stats["failed_tickers"] == {}
    quotes = []
    at_close = datetime(DAY.year, DAY.month, DAY.day, 16, 0, tzinfo=dr.NY)
    out, stats, _asked = yahoo_and_alpaca(names, late, quote=lambda t: quotes.append(t) or (777.0, at_close, late[-1][1]))
    assert out["MU"][-1] == out["AMD"][-1] == (DAY, 777.0) and stats["unfilled"] == {}
    assert stats["quote_filled_tickers"] == ["AMD", "MU"] and quotes == ["MU", "AMD"]  # one quote read each


@pytest.mark.unit
def test_a_name_yahoo_lists_with_a_hole_is_read_whole_from_alpaca(yahoo_and_alpaca):
    """2026-12-23: Yahoo priced the day and not the session before, so 14
    names had no daily move."""
    whole = [(d, 1.001 * c) for d, c in spy_bars()]  # told apart, on the same scale
    before = whole[-2][0]
    names = {
        "NVDA": [(d, float("nan") if d == before else c) for d, c in spy_bars()],  # listed, no price
        "AMD": [(d, c) for d, c in spy_bars() if d != before],  # not listed at all
        "INTC": spy_bars()[:-1],  # the day itself is late
        "MU": ConnectionError("down"),
        "MSFT": spy_bars(),  # complete: nothing is asked
        "0700.HK": spy_bars()[:-1],  # not Alpaca's market
    }
    out, stats, asked = yahoo_and_alpaca(names, whole)
    assert asked == ["NVDA", "AMD", "INTC", "MU"]
    assert all(out[t] == whole for t in asked)  # one source per series
    assert stats["alpaca_tickers"] == sorted(asked) and stats["failed_tickers"] == {}
    assert set(stats["unfilled"]) == {"0700.HK"}
    assert out["MSFT"] == spy_bars()


@pytest.mark.unit
def test_closes_adjusted_differently_never_replace_yahoo_s(yahoo_and_alpaca):
    """A split Alpaca has not adjusted for yet, or a spin-off it never does,
    would be the name's move of that day."""
    before, ex = spy_bars()[-2][0], spy_bars()[-4][0]
    holed = [(d, c) for d, c in spy_bars() if d != before]
    out, stats, asked = yahoo_and_alpaca({"NVDA": holed}, [(d, c * (8 if d < ex else 1)) for d, c in spy_bars()])
    assert asked == ["NVDA"] and "alpaca_tickers" not in stats
    assert [bar for bar in out["NVDA"] if bar[1] is not None] == holed and (before, None) in out["NVDA"]
    assert stats["unfilled"] == {"NVDA": "previous-close-missing"}


@pytest.mark.unit
def test_only_the_scoreboard_s_sessions_ask_a_second_source(yahoo_and_alpaca):
    old = spy_bars()[2][0]  # 27 sessions before the day
    out, stats, asked = yahoo_and_alpaca({"NVDA": [(d, c) for d, c in spy_bars() if d != old]}, spy_bars())
    assert asked == [] and "alpaca_tickers" not in stats
    assert (old, None) in out["NVDA"]  # still never spanned


@pytest.mark.unit
def test_a_hole_alpaca_cannot_fill_is_never_spanned(yahoo_and_alpaca):
    before = spy_bars()[-2][0]
    holed = [(d, c) for d, c in spy_bars() if d != before]
    out, stats, _asked = yahoo_and_alpaca({"NVDA": holed}, holed)  # no trade that day in either: a halt
    assert (before, None) in out["NVDA"] and dr.day_change(out["NVDA"], DAY) is None
    assert stats["unfilled"] == {"NVDA": "previous-close-missing"} and "alpaca_tickers" not in stats


@pytest.mark.unit
def test_alpaca_failures_stop_the_second_reads(yahoo_and_alpaca):
    def refuse(ticker):
        raise PermissionError("403")

    late = spy_bars()[:-1]
    out, stats, asked = yahoo_and_alpaca(dict.fromkeys(("AAA", "BBB", "CCC"), late), refuse)
    assert asked == ["AAA", "BBB"] and out["CCC"] == late  # two in a row: the rest keep Yahoo's
    assert stats["unfilled"].keys() == {"AAA", "BBB", "CCC"}
    _out, _stats, asked = yahoo_and_alpaca({"AAA": late}, refuse, budget_s=30.0)
    assert asked == []  # no room for the adapter's worst case


@pytest.mark.unit
def test_a_degraded_benchmark_read_is_a_fact_a_message_line_and_explained(tmp_path, archive, monkeypatch):
    cfg = config(tmp_path)
    slot(cfg)
    read = {"source": "cache", "adjustment": "split", "yahoo_attempts": 2, "through": "2026-11-03",
            "problem": "day-missing", "not_used": {"yahoo": "RuntimeError", "alpaca": "no-keys"},
            "cached_at": "2026-11-03T22:05:00+00:00"}

    def degraded(tickers, fetch=None, budget_s=0, *, first=(), stats=None, **k):
        stats.update(skipped=0, failed=0, benchmark={"SPY": read})
        return prices_for("NVDA", "FN")

    monkeypatch.setattr(dr, "closes", degraded)
    prompts = []
    text = dr.review_day(cfg, DAY, send=None, runner=lambda prompt, timeout_s: prompts.append(prompt) or review())
    facts = json.loads(prompts[0][prompts[0].index('{"date"'):])
    assert facts["price_reads"]["benchmark"] == {"SPY": read}
    assert "benchmark 只在基准 SPY 不是 Yahoo 第一次读取就完整拿到时出现" in prompts[0]
    assert ("⚠️ 基准 SPY 行情来自本地缓存的此前完整行情（写于 2026-11-03 22:05 UTC），收盘截至 2026-11-03；"
            "未用：yahoo（RuntimeError）、alpaca（no-keys）；仍不完整：day-missing") in text

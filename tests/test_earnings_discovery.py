"""specs/earnings-discovery.md — offline: every source is a fixture."""

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pandas as pd
import pytest

from pipeline import earnings_discovery as ed, news_feed, orchestrator, research_digest
from pipeline.config import PipelineConfig
from tradingagents.dataflows import alpaca_bars

pytestmark = pytest.mark.unit

TODAY = date(2026, 11, 5)  # a Thursday
NOW = datetime(2026, 11, 5, 13, 0, tzinfo=timezone.utc)  # 08:00 New York
AGENT = "test-agent"
APPLOVIN = 1751008
TICKERS = {str(i): {"cik_str": cik, "ticker": t, "title": title} for i, (cik, t, title) in enumerate([
    (APPLOVIN, "APP", "AppLovin Corp"),
    (10, "AAA", "Alpha Widgets Inc"),
    (11, "BBB", "Beta Widgets Inc"),
    (12, "JPM", "JPMorgan Chase & Co"),
    (12, "JPM-PC", "JPMorgan Chase & Co"),
    (13, "TGT", "Target Corp"),
    (14, "FORGF", "Foreign Ordinary Ltd"),
    (15, "NVDA", "NVIDIA CORP"),
])}


def hit(adsh, cik=APPLOVIN, ticker="APP", items=("2.02", "9.01"), form="8-K", file_date="2026-11-04", sic="7372"):
    return {"_id": f"{adsh}:ex.htm", "_source": {
        "form": form, "file_date": file_date, "items": list(items), "adsh": adsh, "ciks": [f"{cik:010d}"],
        "sics": [sic], "display_names": [f"Name  ({ticker})  (CIK {cik:010d})"]}}


def sec_get(hits=(), fail_days=(), tickers=TICKERS, page=100):
    def get(url, agent):
        assert agent == AGENT
        if url == news_feed.COMPANY_TICKERS_URL:
            return tickers
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert query["forms"] == "8-K" and query["startdt"] == query["enddt"]
        if query["startdt"] in fail_days:
            raise ConnectionError("down")
        rows = [h for h in hits if h["_source"]["file_date"] == query["startdt"]]
        start = int(query["from"])
        return {"hits": {"total": {"value": len(rows), "relation": "eq"}, "hits": rows[start:start + page]}}

    return get


def calendar(monkeypatch, rows):
    frame = pd.DataFrame(rows, columns=["Symbol", "Company", "Event Start Date", "Timing"]).set_index("Symbol")
    monkeypatch.setattr(ed, "_calendar_page", lambda start, end, offset: frame.iloc[offset:offset + 100])


def run(tmp_path, *, get=None, briefs=None, now=NOW, prices=False, **kwargs):
    brief_dir = tmp_path / "briefs"
    brief_dir.mkdir(exist_ok=True)
    for name, text in (briefs or {}).items():
        (brief_dir / name).write_text(text, encoding="utf-8")
    return ed.run(tmp_path / "state", brief_dir, tmp_path / "pools", now=now, user_agent=AGENT,
                  sec_get=get or sec_get(), prices=prices, **kwargs)


def by_symbol(snapshot):
    return {c["symbol"]: c for c in snapshot["candidates"]}


def test_enabled_needs_an_agent_and_no_off_switch():
    assert not ed.enabled({})
    assert ed.enabled({news_feed.SEC_USER_AGENT_ENV: "x"})
    assert not ed.enabled({news_feed.SEC_USER_AGENT_ENV: "x", ed.ENABLE_ENV: "off"})


def test_a_macro_only_mention_enters_the_pool(tmp_path):
    brief = ("AppLovin reported after the close. JPMorgan Chase said the target was met.\n"
             "See https://example.com/AAA and IT, AI, ALL, NOW are words.\n")
    snapshot = run(tmp_path, briefs={"2026-11-05.cn.md": brief})

    found = by_symbol(snapshot)
    assert set(found) == {"APP", "JPM"}
    assert found["APP"]["tier"] == 4 and found["APP"]["reasons"] == ["brief 2026-11-05.cn.md"]
    assert snapshot["coverage"]["calendar"]["status"] == "failed"
    assert snapshot["coverage"]["briefs"] == {"status": "ok", "briefs": 1, "mentions": 2}


def test_name_matching_is_conservative():
    companies = ed.Companies({int(r["cik_str"]): (r["title"], []) for r in TICKERS.values()})
    for row in TICKERS.values():
        companies.by_cik[row["cik_str"]][1].append(row["ticker"])
    companies = ed.Companies(companies.by_cik)

    found = ed.find_mentions("Target prices; an alpha widgets market. $AAA and (NYSE: BBB). Nvidia.", companies)

    assert set(found) == {"AAA", "BBB", "NVDA"}


def test_disclosures_need_item_202_and_one_us_symbol_and_dedupe(tmp_path):
    hits = [
        hit("0001751008-26-000068"),
        hit("0001751008-26-000068"),  # a second document of the same filing
        hit("0000000010-26-000001", 10, "AAA", items=("2.020", "9.01")),
        hit("0000000011-26-000001", 11, "BBB", form="8-K/A"),
        hit("0000000012-26-000001", 12, "JPM, JPM-PC"),
        hit("0000000014-26-000001", 14, "FORGF"),
        hit("0000000013-26-000001", 13, "ZZZ"),  # disagrees with SEC's ticker
    ]
    hits[0]["_source"]["ciks"] = [f"{APPLOVIN:010d}"]
    both = hit("0000000099-26-000001", 10, "AAA, BBB")
    both["_source"]["ciks"] = ["0000000010", "0000000011"]

    snapshot = run(tmp_path, get=sec_get([*hits, both], page=2))
    again = run(tmp_path, get=sec_get([*hits, both]), now=NOW + timedelta(hours=1))

    assert set(by_symbol(snapshot)) == {"APP", "JPM"}
    assert snapshot["coverage"]["sec"]["rejected"] == {"ambiguous": 1, "unmapped": 2}
    disclosure = by_symbol(again)["APP"]["disclosure"]
    assert disclosure["first_observed_at"] == "2026-11-05T13:00:00Z"
    assert disclosure["url"].endswith("/1751008/000175100826000068/0001751008-26-000068-index.htm")
    pool = json.loads((ed.root_dir(tmp_path / "state") / "pool.json").read_text())
    assert len(pool["candidates"]["APP"]["disclosures"]) == 1


def test_an_incomplete_day_is_reported_and_retried(tmp_path):
    first = run(tmp_path, get=sec_get([hit("0001751008-26-000068")], fail_days={"2026-11-02"}))

    assert first["coverage"]["sec"]["status"] == "partial"
    assert first["coverage"]["sec"]["incomplete_dates"] == ["2026-11-02"]
    assert "SEC 缺 11-02" in "\n".join(ed.digest_lines(tmp_path / "state", TODAY))

    # A week after the date it is outside the overlap but still owed.
    later = NOW + timedelta(days=4)
    old = hit("0000000010-26-000001", 10, "AAA", file_date="2026-11-02")
    second = run(tmp_path, get=sec_get([old]), now=later)

    assert "AAA" in by_symbol(second)
    assert second["coverage"]["sec"]["status"] == "ok"


def test_days_missed_beyond_the_lookback_are_gaps(tmp_path):
    run(tmp_path)

    snapshot = run(tmp_path, now=NOW + timedelta(days=14))

    assert snapshot["coverage"]["sec"]["status"] == "partial"
    assert snapshot["coverage"]["sec"]["gap_dates"] == ["2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11"]


def test_calendar_leads_are_paged_and_capped_pages_are_explicit(monkeypatch):
    full = pd.DataFrame([["AAA", "Alpha", pd.Timestamp("2026-11-06"), "AMC"]] * 100,
                        columns=["Symbol", "Company", "Event Start Date", "Timing"]).set_index("Symbol")
    offsets = []
    monkeypatch.setattr(ed, "_calendar_page", lambda s, e, o: offsets.append(o) or full)

    _leads, coverage = ed.fetch_calendar(TODAY)

    assert offsets[:3] == [0, 100, 200] and len(offsets) == ed.CALENDAR_MAX_PAGES
    assert coverage["status"] == "partial" and coverage["note"] == "page cap"
    monkeypatch.setattr(ed, "_calendar_page", lambda s, e, o: full.iloc[0:0])
    assert ed.fetch_calendar(TODAY)[1]["status"] == "empty"


def test_another_day_is_refused(tmp_path):
    with pytest.raises(ValueError, match="today only"):
        run(tmp_path, slot_date=TODAY - timedelta(days=1))
    assert not (tmp_path / "state").exists()


def test_a_total_outage_keeps_the_days_snapshot(tmp_path):
    run(tmp_path, get=sec_get([hit("0001751008-26-000068")]))
    path = ed.root_dir(tmp_path / "state") / "snapshots" / "2026-11-05.json"
    before, lines = path.read_text(), ed.digest_lines(tmp_path / "state", TODAY)

    run(tmp_path, get=sec_get(fail_days={"2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-10-30"}),
        now=NOW + timedelta(hours=1))

    assert path.read_text() == before
    assert ed.digest_lines(tmp_path / "state", TODAY) == lines


def test_reruns_archive_only_a_changed_snapshot(tmp_path):
    get = sec_get([hit("0001751008-26-000068")])
    run(tmp_path, get=get)
    run(tmp_path, get=get, now=NOW + timedelta(hours=1))
    archive = ed.root_dir(tmp_path / "state") / "snapshots" / "archive"
    assert not archive.exists()

    run(tmp_path, get=sec_get([hit("0001751008-26-000068"), hit("0000000010-26-000001", 10, "AAA")]),
        now=NOW + timedelta(hours=2))

    assert len(list(archive.iterdir())) == 1


def test_an_unreadable_pool_is_left_alone(tmp_path):
    root = ed.root_dir(tmp_path / "state")
    root.mkdir(parents=True)
    (root / "pool.json").write_text("{broken")

    with pytest.raises(ValueError):
        run(tmp_path)

    assert (root / "pool.json").read_text() == "{broken"
    assert "未完成" in ed.digest_lines(tmp_path / "state", TODAY)[0]


# -- prices -------------------------------------------------------------------

SESSIONS = [d.date().isoformat() for d in pd.bdate_range("2026-09-01", "2026-11-30")]


def series(jumps=None, volume=1_000_000, price=100.0, skip=()):
    """date -> (close, volume); ``jumps``: day -> (close factor, volume factor)."""
    out = {}
    for day in SESSIONS:
        factor, loud = (jumps or {}).get(day, (1.0, 1.0))
        price *= factor
        if day not in skip:
            out[day] = (price, volume * loud)
    return out


def upto(bars, last):
    return {d: v for d, v in bars.items() if d <= last}


def test_breakout_day_counts_and_reversal():
    disclosure = {"file_date": "2026-11-04"}
    leads = {"2026-11-04": {"timing": "AMC"}}
    bars = series({"2026-11-05": (1.10, 3.0), "2026-11-09": (0.80, 1.0)})
    spy = series(price=500.0)

    first = ed.follow_up(disclosure, leads, upto(bars, "2026-11-05"), upto(spy, "2026-11-05"))

    assert (first["d1"], first["basis"], first["breakout"]) == ("2026-11-05", "calendar-amc", True)
    assert first["checkpoints"] == {"D1": 0.1, "D3": "pending", "D5": "pending", "D10": "pending"}

    later = ed.follow_up({**disclosure, "followup": first}, leads, bars, spy)

    assert later["checkpoints"]["D3"] == pytest.approx(-0.12)  # D3 = 11-09, the third session
    assert later["reversal"] and later["status"] == "done"
    outage = ed.follow_up({**disclosure, "followup": later}, leads, {}, spy)
    assert outage["checkpoints"] == later["checkpoints"]


def test_unknown_timing_waits_for_both_sessions_and_keeps_non_breakouts():
    disclosure = {"file_date": "2026-11-04"}
    bars = series({"2026-11-05": (1.02, 1.5)})
    spy = series(price=500.0)

    assert ed.follow_up(disclosure, {}, upto(bars, "2026-11-04"), upto(spy, "2026-11-04")) == {"status": "pending"}
    record = ed.follow_up(disclosure, {}, bars, spy)

    assert (record["d1"], record["basis"], record["breakout"]) == ("2026-11-05", "volume-inferred", False)
    assert record["status"] == "done"


def test_liquidity_and_missing_bars_are_conservative():
    disclosure = {"file_date": "2026-11-04"}
    leads = {"2026-11-04": {"timing": "BMO"}}
    spy = series(price=500.0)
    thin = ed.follow_up(disclosure, leads, series({"2026-11-04": (1.2, 5.0)}, volume=1000), spy)
    assert thin["liquid"] is False and thin["breakout"] is False

    holed = ed.follow_up(disclosure, leads, series(skip={"2026-11-06"}), spy)
    assert holed["checkpoints"]["D3"] == "missing" and holed["checkpoints"]["D5"] == 0.0

    short = ed.follow_up(disclosure, leads, series(skip={SESSIONS[SESSIONS.index("2026-11-04") - 3]}), spy)
    assert short == {"status": "no-data"}


def test_only_finished_sessions_are_priced():
    frame = pd.DataFrame({"Date": [pd.Timestamp("2026-11-04"), pd.Timestamp("2026-11-05")],
                          "Close": [1.0, 2.0], "Volume": [10, 10]})

    assert list(ed.finished_bars(frame, NOW)) == ["2026-11-04"]
    assert list(ed.finished_bars(frame, NOW + timedelta(hours=9))) == ["2026-11-04", "2026-11-05"]


class Bars:
    def __init__(self, data, reject=()):
        self.data, self.reject, self.calls = data, set(reject), []

    def get_stock_bars(self, request):
        symbols = request.symbol_or_symbols
        self.calls.append(symbols)
        if self.reject & set(symbols):
            raise ValueError("invalid symbol")
        return SimpleNamespace(data={s: self.data[s] for s in symbols if s in self.data})


def bar(day, close=10.0, volume=100):
    stamp = datetime.fromisoformat(day + "T05:00:00+00:00")
    return SimpleNamespace(timestamp=stamp, open=close, high=close, low=close, close=close, volume=volume)


def test_batch_bars_are_split_only_and_isolate_a_bad_symbol(monkeypatch):
    client = Bars({"AAA": [bar("2026-11-04")], "BRK.B": [bar("2026-11-04")]}, reject={"BAD"})
    monkeypatch.setattr(alpaca_bars, "_bars_client", lambda *a: client)
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")

    frames, unread = alpaca_bars.fetch_daily_bars_batch(["AAA", "BAD", "BRK-B", "NONE"], NOW, now=NOW)

    assert set(frames) == {"AAA", "BRK-B"} and unread == ["BAD"]


def test_a_quote_outage_degrades_without_erasing(tmp_path):
    get = sec_get([hit("0001751008-26-000068")])

    snapshot = run(tmp_path, get=get, prices=True)  # the offline guard refuses the client

    assert snapshot["coverage"]["prices"]["status"] == "failed"
    assert "APP" in by_symbol(snapshot)


def test_priority_peers_and_missed_names(tmp_path, monkeypatch):
    calendar(monkeypatch, [["BBB", "Beta", pd.Timestamp("2026-11-06"), "AMC"],
                           ["AAA", "Alpha", pd.Timestamp("2026-11-06"), "BMO"],
                           ["FORGF", "Foreign", pd.Timestamp("2026-11-06"), "BMO"]])
    pools = tmp_path / "pools" / "us"
    pools.mkdir(parents=True)
    (pools / "2026-11-05.json").write_text(json.dumps({
        "as_of_date": "2026-11-05", "session": "us", "generated_at": "2026-11-05T12:00:00Z", "generator": "test",
        "core": [{"ticker": "AAA"}]}))

    snapshot = run(tmp_path, get=sec_get([hit("0001751008-26-000068")]))

    found = by_symbol(snapshot)
    assert [c["symbol"] for c in snapshot["candidates"]] == ["APP", "BBB", "AAA"]
    assert (found["APP"]["tier"], found["BBB"]["tier"], found["AAA"]["in_trading_pool"]) == (2, 5, True)
    assert snapshot["coverage"]["calendar"]["unmapped"] == 1
    lines = ed.digest_lines(tmp_path / "state", TODAY)
    assert any(line.startswith("• 交易股票池未覆盖 1 只：APP") for line in lines)

    companies = ed.Companies({10: ("Alpha", ["AAA"]), APPLOVIN: ("AppLovin", ["APP"])})
    pool = {}
    ed.merge(pool, companies, [{"symbol": "AAA", "date": "2026-11-06", "timing": None}],
             [{"symbol": "APP", "adsh": "a", "file_date": "2026-11-04", "url": "u"}], [], TODAY, "t", True)
    pool["APP"]["disclosures"][0]["followup"] = {"breakout": True}
    ranked = ed.prioritise(pool, {str(APPLOVIN): "7372", "10": "7372"}, {"AAA"}, TODAY)
    assert [(c["symbol"], c["tier"]) for c in ranked] == [("APP", 1), ("AAA", 3)]


def test_the_digest_shortlist_is_bounded_and_drops_no_candidate(tmp_path, monkeypatch):
    symbols = [f"Q{a}{b}" for a in "ABCDEF" for b in "ABCDEFGHIJKLMNOPQRSTUVWXY"]
    tickers = {str(i): {"cik_str": 100 + i, "ticker": s, "title": f"{s} Inc"} for i, s in enumerate(symbols)}
    calendar(monkeypatch, [[s, s, pd.Timestamp("2026-11-06"), "AMC"] for s in symbols])

    snapshot = run(tmp_path, get=sec_get(tickers=tickers))

    assert len(snapshot["candidates"]) == len(symbols) == 150
    lines = ed.digest_lines(tmp_path / "state", TODAY)
    assert len(lines) <= ed.DIGEST_MAX_LINES and all(len(line) <= ed.DIGEST_LINE_CHARS for line in lines)
    assert any("另 142 只" in line for line in lines)


# -- integration --------------------------------------------------------------


def test_the_digest_appends_the_report_after_the_summary_call(tmp_path, monkeypatch):
    config = PipelineConfig(state_dir=tmp_path / "state")
    ed._write_report(ed.root_dir(config.state_dir), TODAY, "t", ["🔎 财报发现 APP"])
    brief = config.ticker_brief_dir / "MSFT" / "2026-11-05.md"
    brief.parent.mkdir(parents=True)
    prompts = []
    monkeypatch.setattr(research_digest, "_run_summary", lambda p: prompts.append(p) or '{"macro": "", "tickers": []}')
    config.macro_brief_dir.mkdir(parents=True)
    (config.macro_brief_dir / "2026-11-05.us.md").write_text("## Surprises & Watchlist\nRates.\n")

    text = research_digest.build_digest(config, "us", TODAY, now=NOW)

    assert text.endswith("\n\n🔎 财报发现 APP")
    assert prompts and all("财报发现" not in p and "APP" not in p for p in prompts)
    assert "财报发现" not in research_digest.build_digest(config, "cn", TODAY, now=NOW)


@pytest.mark.parametrize("scheduled,session,agent,expected", [
    (True, "us", AGENT, 1), (False, "us", AGENT, 0), (True, "cn", AGENT, 0), (True, "us", "", 0)])
def test_only_the_scheduled_us_slot_observes(tmp_path, monkeypatch, scheduled, session, agent, expected):
    calls = []
    monkeypatch.setattr(ed, "run", lambda *a, **k: calls.append(k))
    monkeypatch.setenv(news_feed.SEC_USER_AGENT_ENV, agent)
    slot = orchestrator.Orchestrator(PipelineConfig(state_dir=tmp_path), session, registry=(),
                                     runner=lambda *a, **k: None, clock=lambda: NOW)
    slot.scheduled = scheduled

    slot._discover_earnings()

    assert len(calls) == expected


def test_the_hook_isolates_a_failing_run(tmp_path, monkeypatch):
    monkeypatch.setattr(ed, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setenv(news_feed.SEC_USER_AGENT_ENV, AGENT)
    slot = orchestrator.Orchestrator(PipelineConfig(state_dir=tmp_path), "us", registry=(),
                                     runner=lambda *a, **k: None, clock=lambda: NOW)
    slot.scheduled = True

    assert slot.run_slot() == 0


def test_the_scheduled_entry_marks_itself(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(orchestrator.Orchestrator, "run_slot", lambda self: seen.append(self.scheduled) or 0)
    config = PipelineConfig(state_dir=tmp_path)
    at = datetime.fromisoformat(f"2026-11-05T{config.sessions['us'].slot_time}:00-05:00")

    orchestrator.run_slot_if_due(config, "us", clock=lambda: at, registry=(), runner=lambda *a, **k: None)

    assert seen == [True]


def test_the_preview_refuses_the_live_state_dir(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "live"))

    assert ed.main(["--state-dir", str(tmp_path / "live" / "x")]) == 2
    assert "outside the live state dir" in capsys.readouterr().err

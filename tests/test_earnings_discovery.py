"""specs/earnings-discovery.md — offline: every source is a fixture."""

import errno
import io
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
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


def submissions(cik, *filings):
    """EDGAR submissions with ``(accession, form, acceptanceDateTime)`` rows."""
    return {"cik": f"{cik:010d}", "filings": {"recent": {
        "accessionNumber": [f[0] for f in filings], "form": [f[1] for f in filings],
        "acceptanceDateTime": [f[2] for f in filings]}}}


def sec_get(hits=(), fail_days=(), tickers=TICKERS, page=100, filed=None, asked=None):
    def get(url, agent):
        assert agent == AGENT
        if url == news_feed.COMPANY_TICKERS_URL:
            return tickers
        if url.startswith("https://data.sec.gov/submissions/"):
            cik = int(url.rsplit("CIK", 1)[1].split(".")[0])
            if asked is not None:
                asked.append(cik)
            if cik not in (filed or {}):
                raise ConnectionError("down")
            return filed[cik]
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
    run(tmp_path)  # 2026-11-05 is read at 08:00 New York only

    snapshot = run(tmp_path, now=NOW + timedelta(days=14))
    again = run(tmp_path, now=NOW + timedelta(days=14, hours=1))

    gaps = ["2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11"]
    assert snapshot["coverage"]["sec"]["status"] == "partial"
    assert snapshot["coverage"]["sec"]["gap_dates"] == gaps
    assert again["coverage"]["sec"]["gap_dates"] == gaps  # a rerun does not hide them
    run(tmp_path, now=NOW + timedelta(days=35))  # past the 16 days its filings would be listed
    last = run(tmp_path, now=NOW + timedelta(days=35, hours=1))
    assert not set(gaps) & set(last["coverage"]["sec"]["gap_dates"])


def test_a_day_read_before_it_ended_is_read_again(tmp_path):
    first = run(tmp_path)
    assert first["coverage"]["sec"]["status"] == "ok"  # today being unfinished is no hole
    assert first["coverage"]["sec"]["provisional_date"] == "2026-11-05"
    assert first["coverage"]["sec"]["incomplete_dates"] == []

    late = hit("0001751008-26-000068", file_date="2026-11-05")  # filed after that morning
    tuesday = run(tmp_path, get=sec_get([late]), now=NOW + timedelta(days=5))

    assert "APP" in by_symbol(tuesday)
    assert tuesday["coverage"]["sec"]["status"] == "ok" and not tuesday["coverage"]["sec"]["gap_dates"]


def test_a_failed_read_of_today_is_listed(tmp_path):
    coverage = run(tmp_path, get=sec_get(fail_days={"2026-11-05"}))["coverage"]["sec"]

    assert (coverage["status"], coverage["incomplete_dates"]) == ("partial", ["2026-11-05"])


@pytest.mark.parametrize("complete,companies_known,kept", [
    (True, True, False), (False, True, True), (True, False, True)])
def test_a_complete_calendar_supersedes_dates_it_no_longer_lists(complete, companies_known, kept):
    companies = ed.Companies({10: ("Alpha", ["AAA"]), 11: ("Beta", ["BBB"])})
    pool = {}
    lead = {"symbol": "AAA", "date": "2026-11-10", "timing": "AMC"}
    ed.merge(pool, companies, [lead, {**lead, "date": "2026-11-04"}], [], [], TODAY, "t", True)

    ed.merge(pool, companies if companies_known else None, [{**lead, "symbol": "BBB"}], [], [], TODAY, "t",
             complete)

    assert ("2026-11-10" in pool["AAA"]["leads"]) == kept
    assert "2026-11-04" in pool["AAA"]["leads"]  # the past date stays timing evidence
    assert ("AAA" in [c["symbol"] for c in ed.prioritise(pool, {}, set(), TODAY)]) == kept


def test_a_stale_trading_pool_is_named(tmp_path):
    pools = tmp_path / "pools" / "us"
    pools.mkdir(parents=True)
    (pools / "2026-11-04.json").write_text(json.dumps({
        "as_of_date": "2026-11-04", "session": "us", "generated_at": "2026-11-04T12:00:00Z", "generator": "test",
        "core": [{"ticker": "AAA"}]}))

    snapshot = run(tmp_path, get=sec_get([hit("0001751008-26-000068")]))

    assert snapshot["coverage"]["pool"] == {"status": "stale", "as_of": "2026-11-04"}
    assert any(line.startswith("• 交易股票池（11-04 旧池）未覆盖 1 只") for line in
               ed.digest_lines(tmp_path / "state", TODAY))


def test_a_long_follow_up_line_keeps_whole_names_only():
    moves = {"D1": 0.1234, "D3": -0.2345, "D5": 0.3456, "D10": -0.4567}
    candidates = [{"symbol": s, "tier": 1, "in_trading_pool": True, "disclosure": {"followup": {
        "basis": ed.FALLBACK_BASIS, "breakout": True, "reversal": True, "checkpoints": moves}}}
        for s in ("AAAA", "BBBB", "CCCC", "DDDD")]
    read = {"status": "ok"}

    lines = ed.digest_text(candidates, {"calendar": read, "sec": read, "briefs": read, "prices": read})

    line = next(line for line in lines if line.startswith("• 相对 SPY"))
    assert len(line) <= ed.DIGEST_LINE_CHARS and line.endswith(" 等")
    shown = line.removesuffix(" 等").split("：", 1)[1].split("；")
    assert 0 < len(shown) < 4
    assert all(part.endswith("D1 +12.3% D3 -23.4% D5 +34.6% D10 -45.7%") for part in shown)


def test_the_digest_marks_every_name_and_date_it_leaves_out():
    candidates = [{"symbol": f"AA{c}", "tier": 1, "in_trading_pool": True,
                   "disclosure": {"followup": {"checkpoints": {"D1": 0.01}}}} for c in "ABCDEF"]
    read = {"status": "ok"}
    dates = ["2026-12-24", "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31",
             "2027-01-04", "2027-01-05", "2027-01-06"]
    sec = {"status": "partial", "incomplete_dates": dates[3:], "gap_dates": dates[:4]}

    lines = ed.digest_text(candidates, {"calendar": read, "sec": sec, "briefs": read, "prices": read})

    line = next(line for line in lines if line.startswith("• 相对 SPY"))
    assert line.endswith("AAD D1 +1.0% 等") and "AAE" not in line
    assert "（SEC 缺 8 天，仅列最近 6 天：12-29、12-30、12-31、01-04、01-05、01-06）" in lines[-1]
    assert len(lines[-1]) < ed.DIGEST_LINE_CHARS


def test_prices_below_the_warning_share_still_show_the_count():
    read = {"status": "ok"}
    coverage = {"calendar": read, "sec": read, "briefs": read, "prices": {**read, "priced": 52, "requested": 57}}

    assert "行情 正常 52/57" in ed.digest_text([], coverage)[-1]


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


#: APP's shape: a strong, loud day before the announcement and the real
#: reaction the day after it.
DOUBLE = {"2026-11-04": (1.09, 3.0), "2026-11-05": (1.3545, 5.12)}
ACCEPTED = datetime(2026, 11, 4, 21, 8, 17, tzinfo=timezone.utc)  # 16:08 New York


def test_acceptance_after_the_close_picks_the_next_session_not_the_earlier_breakout():
    record = ed.follow_up({"file_date": "2026-11-04"}, {}, series(DOUBLE), series(price=500.0), accepted_at=ACCEPTED)

    assert (record["d1"], record["basis"], record["breakout"]) == ("2026-11-05", "acceptance", True)
    assert (record["volume_ratio"] > 2, record["checkpoints"]["D1"]) == (True, pytest.approx(0.3545))


@pytest.mark.parametrize("stamp,d1", [
    ("2026-11-04T12:00:00+00:00", "2026-11-04"),  # 07:00 New York, before the open
    ("2026-11-04T14:30:00+00:00", "2026-11-05"),  # 09:30: no longer opens after it
    ("2026-11-04T17:00:00+00:00", "2026-11-05"),  # during the session
    ("2026-11-07T12:00:00+00:00", "2026-11-09"),  # a Saturday
])
def test_d1_is_the_first_session_opening_after_acceptance(stamp, d1):
    record = ed.follow_up({"file_date": "2026-11-04", "accepted_at": stamp}, {}, series(), series(price=500.0))

    assert (record["d1"], record["basis"]) == (d1, "acceptance")


def test_unknown_timing_falls_back_to_the_session_after_the_filing_date():
    disclosure = {"file_date": "2026-11-04"}
    bars, spy = series(DOUBLE), series(price=500.0)

    # However strong the filing day was, it is not chosen, early or late.
    assert ed.follow_up(disclosure, {}, upto(bars, "2026-11-04"), upto(spy, "2026-11-04")) == {"status": "pending"}
    record = ed.follow_up(disclosure, {}, bars, spy)

    assert (record["d1"], record["basis"], record["status"]) == ("2026-11-05", "file-date-fallback", "done")
    with pytest.raises(ValueError, match="time zone"):
        ed.follow_up(disclosure, {}, bars, spy, accepted_at=datetime(2026, 11, 4, 16, 8))


def test_better_evidence_revises_a_fallback_and_keeps_what_it_replaces():
    disclosure = {"file_date": "2026-11-04"}
    bars, spy = series(DOUBLE), series(price=500.0)
    fallback = {**disclosure, "followup": ed.follow_up(disclosure, {}, bars, spy)}
    premarket = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)

    blind = ed.follow_up(fallback, {}, {}, spy, accepted_at=premarket)
    assert (blind["d1"], blind["basis"]) == ("2026-11-05", "file-date-fallback")
    revised = ed.follow_up(fallback, {}, bars, spy, accepted_at=premarket)

    assert (revised["d1"], revised["basis"]) == ("2026-11-04", "acceptance")
    assert (revised["revised_from"]["d1"], revised["revised_from"]["basis"]) == ("2026-11-05", "file-date-fallback")
    assert ed.follow_up({**disclosure, "followup": revised}, {}, bars, spy)["d1"] == "2026-11-04"


def test_acceptance_overrules_only_a_calendar_it_contradicts():
    bars, spy = series(), series(price=500.0)
    disclosure = {"file_date": "2026-11-04"}
    bmo, amc = {"2026-11-04": {"timing": "BMO"}}, {"2026-11-04": {"timing": "AMC"}}

    # An 8-K filed late in the day does not move a pre-market release.
    assert ed.follow_up(disclosure, bmo, bars, spy, accepted_at=ACCEPTED)["basis"] == "calendar-bmo"
    early = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)
    record = ed.follow_up(disclosure, amc, bars, spy, accepted_at=early)
    assert (record["d1"], record["basis"]) == ("2026-11-04", "acceptance")


def test_a_bar_spy_lacks_is_missing_not_a_holiday():
    disclosure = {"file_date": "2026-11-04", "accepted_at": "2026-11-04T21:08:17Z"}

    record = ed.follow_up(disclosure, {}, series(DOUBLE), series(price=500.0, skip={"2026-11-05"}))

    assert record == {"status": "no-data"}  # never moved on to 11-06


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


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status_code = status


@pytest.mark.parametrize("error", [
    Refused(429, "too many requests"), Refused(401, "unauthorized"),
    Refused(403, "subscription does not permit querying recent SIP data"),
    Refused(400, "invalid timeframe"), RuntimeError("unexpected")])
def test_a_systemic_refusal_ends_the_batch_read(monkeypatch, error):
    calls = []

    def get_stock_bars(request):
        calls.append(request.symbol_or_symbols)
        raise error

    monkeypatch.setattr(alpaca_bars, "_bars_client", lambda *a: SimpleNamespace(get_stock_bars=get_stock_bars))
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")
    symbols = [f"Q{a}{b}" for a in "ABCDEFGHIJKL" for b in "ABCDEFGHIJKLMNOPQRSTUVWXY"]

    frames, unread = alpaca_bars.fetch_daily_bars_batch(symbols, NOW, now=NOW)

    assert len(calls) == 1 and not frames and sorted(unread) == sorted(symbols)


def test_a_400_naming_a_symbol_is_still_split(monkeypatch):
    client = Bars({"AAA": [bar("2026-11-04")]})
    answer = client.get_stock_bars

    def get_stock_bars(request):
        if "BAD" in request.symbol_or_symbols:
            raise Refused(400, '{"message":"invalid symbol: BAD"}')
        return answer(request)

    monkeypatch.setattr(alpaca_bars, "_bars_client", lambda *a: SimpleNamespace(get_stock_bars=get_stock_bars))
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "s")

    frames, unread = alpaca_bars.fetch_daily_bars_batch(["AAA", "BAD"], NOW, now=NOW)

    assert list(frames) == ["AAA"] and unread == ["BAD"]


def test_a_quote_outage_degrades_without_erasing(tmp_path):
    get = sec_get([hit("0001751008-26-000068")])

    snapshot = run(tmp_path, get=get, prices=True)  # the offline guard refuses the client

    assert snapshot["coverage"]["prices"]["status"] == "failed"
    assert "APP" in by_symbol(snapshot)


LATER = datetime(2026, 11, 7, 13, 0, tzinfo=timezone.utc)  # a Saturday morning
FIRST = "0001751008-26-000068"


def quotes(monkeypatch, data, unread=()):
    """``fetch_daily_bars_batch`` over fixture series."""
    def batch(symbols, start, **kwargs):
        frames = {s: pd.DataFrame([(pd.Timestamp(d), c, v) for d, (c, v) in data[s].items()],
                                  columns=["Date", "Close", "Volume"]) for s in symbols if s in data}
        return frames, [s for s in symbols if s in unread]

    monkeypatch.setattr(alpaca_bars, "fetch_daily_bars_batch", batch)


def test_a_run_looks_up_acceptance_and_persists_it(tmp_path, monkeypatch):
    quotes(monkeypatch, {"SPY": series(price=500.0), "APP": series(DOUBLE)})
    filed = {APPLOVIN: submissions(APPLOVIN, (FIRST, "8-K", "2026-11-04T21:08:17.000Z"))}
    asked = []

    snapshot = run(tmp_path, get=sec_get([hit(FIRST)], filed=filed, asked=asked), prices=True, now=LATER)
    again = run(tmp_path, get=sec_get([hit(FIRST)], asked=asked), prices=True, now=LATER + timedelta(hours=1))

    assert asked == [APPLOVIN]  # known now: not asked again
    for disclosure in (by_symbol(snapshot)["APP"]["disclosure"], by_symbol(again)["APP"]["disclosure"]):
        assert disclosure["accepted_at"] == "2026-11-04T21:08:17Z"
        assert disclosure["accepted_basis"] == "edgar-submissions"
        assert (disclosure["followup"]["d1"], disclosure["followup"]["basis"]) == ("2026-11-05", "acceptance")
    assert snapshot["coverage"]["timing"] == {"status": "ok", "wanted": 1, "resolved": 1, "requests": 1,
                                              "calendar": 0, "acceptance": 1, "fallback": 0, "unfollowed": 0}


def test_a_failed_lookup_is_labelled_fallback_and_retried(tmp_path, monkeypatch):
    quotes(monkeypatch, {"SPY": series(price=500.0), "APP": series(DOUBLE)})

    snapshot = run(tmp_path, get=sec_get([hit(FIRST)]), prices=True, now=LATER)

    assert by_symbol(snapshot)["APP"]["disclosure"]["followup"]["basis"] == "file-date-fallback"
    assert snapshot["coverage"]["timing"]["status"] == "failed"
    text = "\n".join(ed.digest_lines(tmp_path / "state", LATER.date()))
    assert "APP†" in text and "时点未知按申报次日 1 条" in text

    filed = {APPLOVIN: submissions(APPLOVIN, (FIRST, "8-K", "2026-11-04T12:00:00.000Z"))}
    later = run(tmp_path, get=sec_get([hit(FIRST)], filed=filed), prices=True, now=LATER + timedelta(hours=1))

    followup = by_symbol(later)["APP"]["disclosure"]["followup"]
    assert (followup["d1"], followup["revised_from"]["d1"]) == ("2026-11-04", "2026-11-05")


@pytest.mark.parametrize("payload", [
    submissions(APPLOVIN + 1, (FIRST, "8-K", "2026-11-04T21:08:17Z")),  # another CIK
    submissions(APPLOVIN, ("0001751008-26-000069", "8-K", "2026-11-04T21:08:17Z")),
    submissions(APPLOVIN, (FIRST, "8-K/A", "2026-11-04T21:08:17Z")),
    submissions(APPLOVIN, (FIRST, "8-K", "2026-11-04T16:08:17")),  # no time zone
    submissions(APPLOVIN, (FIRST, "8-K", "2026-11-08T21:08:17Z")),  # the future
])
def test_an_acceptance_is_taken_only_from_an_exact_past_match(payload):
    pool = {"APP": {"cik": APPLOVIN, "leads": {}, "mentions": [],
                    "disclosures": [{"adsh": FIRST, "file_date": "2026-11-04"}]}}

    coverage = ed.enrich_acceptance(pool, LATER.date(), LATER, AGENT, lambda url, agent: payload)

    assert coverage["resolved"] == 0 and "accepted_at" not in pool["APP"]["disclosures"][0]


def lookup_pool(count, **extra):
    return {f"S{i:02d}": {"cik": 100 + i, "leads": {}, "mentions": [], "avg_dollar_volume": i * 1_000_000,
                          "disclosures": [{"adsh": "a", "file_date": "2026-11-04"}], **extra} for i in range(count)}


def test_lookups_are_capped_ordered_and_stop_on_an_outage(monkeypatch):
    asked = []

    def answer(url, agent):
        asked.append(int(url.rsplit("CIK", 1)[1].split(".")[0]))
        return submissions(asked[-1])

    coverage = ed.enrich_acceptance(lookup_pool(50), LATER.date(), LATER, AGENT, answer)
    assert (coverage["requests"], coverage["status"]) == (ed.ACCEPT_MAX_REQUESTS, "partial")
    assert asked[:2] == [149, 148]  # liquid and largest first

    def down(url, agent):
        raise ConnectionError("down")

    assert ed.enrich_acceptance(lookup_pool(50), LATER.date(), LATER, AGENT, down)["requests"] == 2
    monkeypatch.setattr(ed, "ACCEPT_BUDGET_S", 0.0)
    assert ed.enrich_acceptance(lookup_pool(5), LATER.date(), LATER, AGENT, answer)["requests"] == 0


def test_a_failing_issuer_rotates_behind_the_ones_not_yet_asked():
    pool, asked = lookup_pool(5), []

    def answer(url, agent):
        cik = int(url.rsplit("CIK", 1)[1].split(".")[0])
        asked.append(cik)
        if cik >= 103:  # the two ranked first fail every time
            raise ValueError("bad submissions")
        return submissions(cik, ("a", "8-K", "2026-11-04T21:08:17Z"))

    first = ed.enrich_acceptance(pool, LATER.date(), LATER, AGENT, answer)
    assert (asked, first["status"]) == ([104, 103], "failed")

    second = ed.enrich_acceptance(pool, LATER.date(), LATER, AGENT, answer)

    assert asked[2:] == [102, 101, 100, 104, 103] and second["resolved"] == 3
    assert all("accepted_at" in pool[f"S{i:02d}"]["disclosures"][0] for i in range(3))


def accession(n):
    return f"0000000001-26-{n:06d}"


def test_old_entries_are_pruned_and_never_widen_the_price_window(tmp_path, monkeypatch):
    def ago(days):
        return (TODAY - timedelta(days=days)).isoformat()

    def filing(n, days, status):
        return {"adsh": accession(n), "file_date": ago(days), "followup": {"status": status, "basis": "acceptance"}}

    pool = {"NVDA": {"cik": 1, "name": "Nvidia", "first_observed_at": "t0", "lookup_misses": 3,
                     "leads": {ago(300): {"timing": "AMC"}}, "disclosures": [filing(1, 300, "done")],
                     "mentions": [{"brief": f"{ago(300)}.cn.md", "sha256": "x", "matched": "Nvidia"}]},
            "APP": {"cik": 2, "name": "AppLovin", "first_observed_at": "t0", "leads": {}, "mentions": [],
                    "disclosures": [filing(2, 30, "done"), filing(3, 1, "following")]}}
    mention = {"symbol": "NVDA", "brief": f"{ago(0)}.cn.md", "sha256": "y", "matched": "Nvidia"}
    starts = []
    monkeypatch.setattr(alpaca_bars, "fetch_daily_bars_batch",
                        lambda symbols, start, **kwargs: starts.append(start.date()) or ({}, list(symbols)))

    ed.merge(pool, None, [], [], [mention], TODAY, "t", False)
    ed._prune(tmp_path, pool, ago(ed.RETENTION_DAYS))
    ed.read_prices(pool, TODAY, NOW)

    nvda = pool["NVDA"]
    assert (nvda["leads"], nvda["disclosures"], [m["sha256"] for m in nvda["mentions"]]) == ({}, [], ["y"])
    assert nvda["first_observed_at"] == "t0" and "lookup_misses" not in nvda
    assert [d["adsh"] for d in pool["APP"]["disclosures"]] == [accession(2), accession(3)]
    assert starts == [TODAY - timedelta(days=1 + ed.PRICE_HISTORY_DAYS)]  # not from the settled one

    pool["APP"]["disclosures"][0]["followup"]["status"] = "following"  # still owed: it counts
    ed.read_prices(pool, TODAY, NOW)
    assert starts[-1] == TODAY - timedelta(days=30 + ed.PRICE_HISTORY_DAYS)


def test_a_d10_no_snapshot_held_survives_pruning_in_the_archive(tmp_path, monkeypatch):
    quotes(monkeypatch, {"SPY": series(price=500.0), "APP": series()})
    friday, later = "0001751008-26-000001", "0001751008-26-000002"  # the second, filed 11-03
    get = sec_get([hit(friday, file_date="2026-10-30"), hit(later, file_date="2026-11-03")])
    for day in pd.bdate_range("2026-11-02", "2026-12-09"):  # past both filings' 35 days
        run(tmp_path, get=get, prices=True, now=datetime(day.year, day.month, day.day, 13, tzinfo=timezone.utc))
    root = ed.root_dir(tmp_path / "state")

    listed = [c["disclosure"] for path in (root / "snapshots").glob("*.json")
              for c in json.loads(path.read_text())["candidates"] if c["disclosure"]]
    assert not any(isinstance(d.get("followup", {}).get("checkpoints", {}).get("D10"), float)
                   for d in listed if d["adsh"] == friday)  # computed only after it had left
    assert json.loads((root / "pool.json").read_text())["candidates"] == {}
    for adsh in (friday, later):
        record = json.loads((root / "disclosures" / f"{adsh}.APP.json").read_text())
        assert (record["symbol"], record["cik"], record["disclosure"]["adsh"]) == ("APP", APPLOVIN, adsh)
        assert isinstance(record["disclosure"]["followup"]["checkpoints"]["D10"], float)
    assert not (root / "disclosure_recovery").exists()  # ordinary publications need no second copy


@pytest.mark.parametrize("existing", ['{"schema": 1}', "{broken", b"\xff", None])
def test_a_disclosure_stays_until_its_archive_holds_it(tmp_path, monkeypatch, existing):
    old = {"adsh": accession(1), "file_date": "2026-09-01"}
    pool = {"APP": {"cik": 2, "name": "AppLovin", "leads": {}, "mentions": [], "disclosures": [old]}}
    path = tmp_path / "disclosures" / f"{accession(1)}.APP.json"
    sync = os.fsync
    if existing is None:  # the write itself fails
        def full(*args):
            raise OSError("disk full")

        monkeypatch.setattr(os, "fsync", full)
    else:
        path.parent.mkdir()
        path.write_bytes(existing if isinstance(existing, bytes) else existing.encode())
    before = path.read_bytes() if path.exists() else None

    ed._prune(tmp_path, pool, "2026-10-01")

    assert pool["APP"]["disclosures"] == [old]
    assert (path.read_bytes() if path.exists() else None) == before
    assert ed.read_prices(pool, TODAY, NOW)[2]["requested"] == 0  # awaiting archive, not followed

    monkeypatch.setattr(os, "fsync", sync)
    path.unlink(missing_ok=True)
    crashed = json.loads(json.dumps(pool))  # pool.json as it was, had the run died after archiving
    ed._prune(tmp_path, pool, "2026-10-01")
    written = path.read_bytes()
    assert not (tmp_path / "disclosure_recovery").exists()
    ed._prune(tmp_path, crashed, "2026-10-01")

    assert pool == crashed == {} and path.read_bytes() == written
    assert [p.read_bytes() for p in recovered(tmp_path)] == [written]


def aged(root):
    """A pool holding one disclosure due for the archive, its archive path (the
    directory exists) and the exact bytes that belong there."""
    old = {"adsh": accession(1), "file_date": "2026-09-01"}
    pool = {"APP": {"cik": 2, "name": "AppLovin é", "first_observed_at": "t0", "leads": {}, "mentions": [],
                    "disclosures": [old]}}
    path = root / "disclosures" / f"{accession(1)}.APP.json"
    path.parent.mkdir(parents=True)
    content = ed._dump({"schema": 1, "symbol": "APP", "cik": 2, "name": "AppLovin é", "disclosure": old})
    return pool, path, content.encode("utf-8")


def kept(pool):
    """The archive did not take the disclosure: the pool still has it."""
    return [d["adsh"] for row in pool.values() for d in row["disclosures"]] == [accession(1)]


def recovered(root):
    """Everything in the recovery directory, temporary files included."""
    folder = root / "disclosure_recovery"
    return sorted(folder / name for name in os.listdir(folder)) if folder.exists() else []


def acknowledge(path):
    """The operator's one-time permission to republish ``path``."""
    ack = path.with_name(path.name + ".republish")
    ack.mkdir()
    return ack


def stuck(real):
    """An ``os.unlink`` that cannot remove hidden (temporary) names."""
    def call(target, *args, **kwargs):
        if Path(target).name.startswith("."):
            raise OSError(errno.EIO, "unlink failed")
        return real(target, *args, **kwargs)

    return call


def failing(code, real=None, only=None):
    """An OS call that raises ``code`` (for the path ``only``, if given)."""
    def call(target, *args, **kwargs):
        if only is None or str(target) == str(only):
            raise OSError(code, os.strerror(code))
        return real(target, *args, **kwargs)

    return call


def test_a_transient_stat_error_never_replaces_a_different_archive(tmp_path, monkeypatch):
    """C8: Path.exists() reads a stat EIO as absent on Python 3.14; the archive
    was replaced and the pool's last copy dropped."""
    root = ed.root_dir(tmp_path / "state")
    pool, path, _data = aged(root)
    path.write_bytes(b"another record\n")
    (root / "pool.json").write_text(json.dumps({"candidates": pool, "sec_days": {}, "sics": {}}), encoding="utf-8")

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", failing(errno.EIO, os.stat, path))
        run(tmp_path)

    assert path.read_bytes() == b"another record\n"
    assert kept(json.loads((root / "pool.json").read_text(encoding="utf-8"))["candidates"])
    assert os.listdir(path.parent) == [path.name]


@pytest.mark.parametrize("call,code,error", [
    ("open", errno.EIO, "OSError"), ("fstat", errno.EIO, "OSError"),
    ("fstat", errno.ENOENT, "FileNotFoundError"),  # once open, the file is not absent
])
@pytest.mark.parametrize("same", [True, False])
def test_an_unreadable_archive_fails_closed(tmp_path, monkeypatch, caplog, call, code, error, same):
    pool, path, data = aged(tmp_path)
    before = data if same else b"another record\n"
    path.write_bytes(before)

    with monkeypatch.context() as patch:
        patch.setattr(os, call, failing(code, os.open, path) if call == "open" else failing(code))
        ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and path.read_bytes() == before and os.listdir(path.parent) == [path.name]
    assert f"archive {path.name} failed ({error})" in caplog.text and "archive_unsynced" not in pool["APP"]

    ed._prune(tmp_path, pool, "2026-10-01")  # readable again
    assert (pool == {}) is same and path.read_bytes() == before
    assert [p.read_bytes() for p in recovered(tmp_path)] == ([data] if same else [])


class ShortWriter(io.BufferedWriter):
    """A disk that fills up partway through the record."""

    def write(self, data):
        super().write(data[:5])
        raise OSError(errno.ENOSPC, "disk full")


@pytest.mark.parametrize("target, replacement", [
    ("tempfile.mkstemp", lambda **kwargs: failing(errno.ENOSPC)(None)),
    ("os.fdopen", lambda fd, mode: ShortWriter(io.FileIO(fd, mode))),
    ("os.fsync", failing(errno.EIO)),
    ("os.link", failing(errno.EPERM)),  # a filesystem without hard links
    ("os.link", failing(errno.EIO)),
])
def test_a_failed_publication_leaves_nothing_and_is_retried(tmp_path, monkeypatch, target, replacement):
    pool, path, data = aged(tmp_path)

    with monkeypatch.context() as patch:
        patch.setattr(target, replacement)
        ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and os.listdir(path.parent) == []

    ed._prune(tmp_path, pool, "2026-10-01")
    assert pool == {} and path.read_bytes() == data and os.listdir(path.parent) == [path.name]
    assert not (tmp_path / "disclosure_recovery").exists()


@pytest.mark.parametrize("winner", ["equal", "different", "unreadable"])
def test_a_writer_that_wins_the_race_is_compared_not_replaced(tmp_path, monkeypatch, winner):
    pool, path, data = aged(tmp_path)
    content = data if winner == "equal" else b"another record\n"
    link = os.link

    def late(source, target, **kwargs):
        if target != path:
            pass  # the recovery copy: nobody races for it
        elif winner == "unreadable":
            path.mkdir()
        else:
            path.write_bytes(content)
        return link(source, target, **kwargs)

    monkeypatch.setattr(os, "link", late)
    ed._prune(tmp_path, pool, "2026-10-01")

    assert pool == {} if winner == "equal" else kept(pool)
    assert path.is_dir() if winner == "unreadable" else path.read_bytes() == content
    assert os.listdir(path.parent) == [path.name]
    copies = recovered(tmp_path)
    assert [p.read_bytes() for p in copies] == ([data] if winner == "equal" else [])
    assert all(p.stat().st_ino != path.stat().st_ino for p in copies)


@pytest.mark.parametrize("kind", ["fifo", "directory", "symlink", "dangling"])
def test_only_a_regular_file_counts_as_the_archive(tmp_path, kind):
    pool, path, data = aged(tmp_path)
    elsewhere = tmp_path / "elsewhere.json"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        path.symlink_to(elsewhere)
        if kind == "symlink":
            elsewhere.write_bytes(data)  # even the right bytes, behind a link
    before = os.lstat(path)

    ed._prune(tmp_path, pool, "2026-10-01")

    after = os.lstat(path)
    assert kept(pool) and (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
    assert elsewhere.exists() is (kind == "symlink")
    assert os.listdir(path.parent) == [path.name] and recovered(tmp_path) == []


@pytest.mark.parametrize("change", [
    lambda data: data.replace(b"\n", b"\r\n"), lambda data: data[:-1], lambda data: data + b"\n",
    lambda data: b"\xef\xbb\xbf" + data, lambda data: b"",
])
def test_an_archive_must_match_byte_for_byte(tmp_path, change):
    pool, path, data = aged(tmp_path)
    path.write_bytes(change(data))

    ed._prune(tmp_path, pool, "2026-10-01")

    assert kept(pool) and path.read_bytes() == change(data) and recovered(tmp_path) == []


def test_a_run_killed_after_publishing_replays_onto_the_same_file(tmp_path, monkeypatch):
    pool, path, data = aged(tmp_path)
    link = os.link

    def killed(source, target, **kwargs):
        link(source, target, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", killed)
        with pytest.raises(KeyboardInterrupt):
            ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and os.listdir(path.parent) == [path.name]
    published = path.stat().st_ino

    ed._prune(tmp_path, pool, "2026-10-01")

    assert pool == {} and path.read_bytes() == data and path.stat().st_ino == published
    assert [p.read_bytes() for p in recovered(tmp_path)] == [data]


@pytest.mark.parametrize("state", ["fresh", "equal", "raced"])
@pytest.mark.parametrize("broken", ["disclosures", "root"])
def test_a_failed_directory_sync_keeps_the_pool_until_a_replay_succeeds(tmp_path, monkeypatch, caplog, state, broken):
    pool, path, data = aged(tmp_path)
    folders = {"disclosures": path.parent, "root": tmp_path, "recovery": tmp_path / "disclosure_recovery"}
    fsync, link, failures, synced, fds = os.fsync, os.link, {broken}, [], []

    def sync(fd):
        fds.append(fd)
        name = next((n for n, d in folders.items() if d.exists() and os.path.samestat(os.fstat(fd), os.stat(d))), None)
        if name:
            assert path.read_bytes() == data  # published before its directory is synced
            synced.append(name)
        if name in failures:
            raise OSError(errno.EIO, "sync failed")
        fsync(fd)

    def late(source, target, **kwargs):
        if target == path:
            path.write_bytes(data)
        return link(source, target, **kwargs)

    if state == "fresh":
        path.parent.rmdir()
    elif state == "equal":
        path.write_bytes(data)
    else:
        monkeypatch.setattr(os, "link", late)
    monkeypatch.setattr(os, "fsync", sync)

    for _attempt in range(2):  # the replay finds an equal file and must still sync
        synced.clear()
        caplog.clear()
        ed._prune(tmp_path, pool, "2026-10-01")
        assert kept(pool) and path.read_bytes() == data and os.listdir(path.parent) == [path.name]
        assert synced == (["disclosures"] if broken == "disclosures" else ["disclosures", "root"])
        assert f"archive {path.name} failed (OSError)" in caplog.text
        assert not folders["recovery"].exists()  # only after the archive itself is settled

    failures.clear()
    synced.clear()
    ed._prune(tmp_path, pool, "2026-10-01")

    assert pool == {} and path.read_bytes() == data
    assert synced == ["disclosures", "root", "recovery", "root"]  # it was there before this run
    assert [p.read_bytes() for p in recovered(tmp_path)] == [data]
    for fd in set(fds):
        with pytest.raises(OSError):  # closed on failure and success alike
            os.fstat(fd)


@pytest.mark.parametrize("state", ["fresh", "present", "raced"])
def test_an_archive_that_failed_a_sync_is_only_released_by_a_new_file(tmp_path, monkeypatch, caplog, state):
    """After a failed writeback the same file can read back and sync from the
    page cache while the disk is wrong."""
    pool, path, data = aged(tmp_path)
    fsync, link, failures, synced, fds = os.fsync, os.link, [errno.EIO], [], []
    winners = [data] if state == "raced" else []

    def sync(fd):
        fds.append(fd)
        opened = os.fstat(fd)
        if path.exists() and os.path.samestat(opened, os.stat(path)):
            synced.append("archive")
            assert os.lseek(fd, 0, os.SEEK_CUR) == len(data)  # the descriptor that read the record
            if failures:
                raise OSError(failures.pop(), "sync failed")
        elif os.path.samestat(opened, os.stat(path.parent)):
            synced.append("disclosures")
        elif os.path.samestat(opened, os.stat(tmp_path)):
            synced.append("root")
        else:
            synced.append("temporary")
        fsync(fd)

    def late(source, target, **kwargs):
        assert target == path  # a marked archive never leads to a recovery copy
        if winners:
            path.write_bytes(winners.pop())
        return link(source, target, **kwargs)

    if state == "present":
        path.write_bytes(data)
    monkeypatch.setattr(os, "link", late)
    monkeypatch.setattr(os, "fsync", sync)

    ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and pool["APP"]["archive_unsynced"] == [accession(1)] and failures == []
    assert synced == (["archive"] if state == "present" else ["temporary", "archive"])
    assert f"archive {path.name} failed (OSError)" in caplog.text
    suspect = path.stat().st_ino

    for _attempt in range(2):  # every sync would succeed now
        pool = json.loads(ed._dump(pool))  # as the next run reads it
        synced.clear()
        caplog.clear()
        ed._prune(tmp_path, pool, "2026-10-01")
        assert kept(pool) and pool["APP"]["archive_unsynced"] == [accession(1)]
        assert synced == [] and "move it aside" in caplog.text
        assert path.stat().st_ino == suspect and path.read_bytes() == data
        assert os.listdir(path.parent) == [path.name]

    ack = acknowledge(path)  # given with the suspect file still there
    ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and not ack.exists() and path.stat().st_ino == suspect
    assert "acknowledge again" in caplog.text and "archive" not in synced

    aside = tmp_path / "suspect.json"
    path.rename(aside)
    acknowledge(path)
    winners.append(data)  # an equal file of another writer is no proof here
    ed._prune(tmp_path, pool, "2026-10-01")
    assert winners == [] and kept(pool) and pool["APP"]["archive_unsynced"] == [accession(1)]

    path.unlink()
    ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and os.listdir(path.parent) == []  # the lost race used it up

    acknowledge(path)
    synced.clear()
    ed._prune(tmp_path, pool, "2026-10-01")

    assert pool == {} and synced == ["disclosures", "temporary", "archive", "disclosures", "root"]
    assert os.listdir(path.parent) == [path.name]
    assert path.read_bytes() == aside.read_bytes() == data and aside.stat().st_ino == suspect
    assert not (tmp_path / "disclosure_recovery").exists()
    for fd in set(fds):
        with pytest.raises(OSError):  # closed on failure and success alike
            os.fstat(fd)


def test_a_repair_whose_directory_sync_fails_needs_the_operator_again(tmp_path, monkeypatch):
    pool, path, data = aged(tmp_path)
    pool["APP"]["archive_unsynced"] = [accession(1)]  # and the suspect was moved aside
    ack = acknowledge(path)

    with monkeypatch.context() as patch:
        patch.setattr(ed, "_sync_dir", failing(errno.EIO, ed._sync_dir, tmp_path))
        ed._prune(tmp_path, pool, "2026-10-01")
    ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and pool["APP"]["archive_unsynced"] == [accession(1)] and path.read_bytes() == data
    assert not ack.exists()

    path.rename(tmp_path / "suspect.json")
    ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and not path.exists()

    acknowledge(path)
    ed._prune(tmp_path, pool, "2026-10-01")
    assert pool == {} and path.read_bytes() == data


@pytest.mark.parametrize("lost", ["file", "directory"])
def test_a_suspect_archive_that_vanished_is_not_republished_unasked(tmp_path, caplog, lost):
    """Losing an unsynced directory entry is not an operator moving it aside."""
    pool, path, data = aged(tmp_path)
    pool["APP"]["archive_unsynced"] = [accession(1)]
    if lost == "directory":
        path.parent.rmdir()

    for _attempt in range(2):
        caplog.clear()
        ed._prune(tmp_path, pool, "2026-10-01")
        assert kept(pool) and pool["APP"]["archive_unsynced"] == [accession(1)]
        assert not path.exists() and path.parent.exists() is (lost == "file")
        assert f"create {path.name}.republish (FileNotFoundError" in caplog.text

    path.parent.mkdir(exist_ok=True)
    acknowledge(path)
    ed._prune(tmp_path, pool, "2026-10-01")
    assert pool == {} and path.read_bytes() == data and os.listdir(path.parent) == [path.name]


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling", "non-empty", "other", "rmdir error", "sync error"])
def test_an_invalid_acknowledgement_allows_nothing(tmp_path, monkeypatch, caplog, kind):
    pool, path, _data = aged(tmp_path)
    pool["APP"]["archive_unsynced"] = [accession(1)]
    ack, elsewhere, attempts = path.with_name(path.name + ".republish"), tmp_path / "elsewhere", []
    if kind == "file":
        ack.write_bytes(b"")
    elif kind in ("symlink", "dangling"):
        ack.symlink_to(elsewhere)
        if kind == "symlink":
            elsewhere.mkdir()
    elif kind == "other":  # the same filing under another symbol
        acknowledge(path.with_name(f"{accession(1)}.MSFT.json"))
    else:
        ack.mkdir()
        if kind == "non-empty":
            (ack / "note").write_text("x", encoding="utf-8")
    before = os.listdir(path.parent)

    with monkeypatch.context() as patch:
        patch.setattr(ed, "_link_new", lambda *args: attempts.append(args))
        if kind == "rmdir error":
            patch.setattr(os, "rmdir", failing(errno.EIO))
        elif kind == "sync error":
            patch.setattr(ed, "_sync_dir", failing(errno.EIO))
        ed._prune(tmp_path, pool, "2026-10-01")

    assert kept(pool) and pool["APP"]["archive_unsynced"] == [accession(1)] and attempts == []
    assert os.listdir(path.parent) == ([] if kind == "sync error" else before)
    assert elsewhere.exists() is (kind == "symlink") and "the operator must" in caplog.text


@pytest.mark.parametrize("step", ["write", "link", "killed", "cleanup"])
def test_an_acknowledgement_allows_one_attempt_however_it_ends(tmp_path, monkeypatch, step):
    pool, path, data = aged(tmp_path)
    pool["APP"]["archive_unsynced"] = [accession(1)]
    ack = acknowledge(path)

    def killed(*args, **kwargs):
        assert not ack.exists()  # used up before anything is published
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if step == "write":
            patch.setattr(os, "fdopen", lambda fd, mode: ShortWriter(io.FileIO(fd, mode)))
        elif step == "cleanup":
            patch.setattr(os, "unlink", stuck(os.unlink))
        else:
            patch.setattr(os, "link", killed if step == "killed" else failing(errno.EIO))
        if step == "killed":
            with pytest.raises(KeyboardInterrupt):
                ed._prune(tmp_path, pool, "2026-10-01")
        else:
            ed._prune(tmp_path, pool, "2026-10-01")
    left = {p: p.stat().st_ino for p in path.parent.iterdir()}
    assert len(left) == (2 if step == "cleanup" else 0)

    ed._prune(tmp_path, pool, "2026-10-01")  # a replay without a new acknowledgement
    assert kept(pool) and pool["APP"]["archive_unsynced"] == [accession(1)]
    assert {p: p.stat().st_ino for p in path.parent.iterdir()} == left

    if step == "cleanup":
        path.rename(tmp_path / "suspect.json")
    acknowledge(path)
    ed._prune(tmp_path, pool, "2026-10-01")
    assert pool == {} and path.read_bytes() == data and path.stat().st_ino not in left.values()


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("kind", ["empty", "non-empty", "file", "dangling", "lstat error"])
def test_a_stray_acknowledgement_blocks_an_unlisted_accession(tmp_path, monkeypatch, caplog, kind, present):
    pool, path, data = aged(tmp_path)
    before, attempts = json.loads(json.dumps(pool)), []
    if present:
        path.write_bytes(data)
    ack = path.with_name(path.name + ".republish")
    if kind == "file":
        ack.write_bytes(b"")
    elif kind == "dangling":
        ack.symlink_to(tmp_path / "nowhere")  # Path.exists() would call it absent
    else:
        ack.mkdir()
        if kind == "non-empty":
            (ack / "note").write_text("x", encoding="utf-8")
    names, inode = sorted(os.listdir(path.parent)), os.lstat(ack).st_ino

    with monkeypatch.context() as patch:
        patch.setattr(ed, "_publish_once", lambda *args: attempts.append(args))
        if kind == "lstat error":
            patch.setattr(os, "lstat", failing(errno.EIO, os.lstat, ack))
        ed._prune(tmp_path, pool, "2026-10-01")

    assert pool == before and attempts == [] and recovered(tmp_path) == []
    assert sorted(os.listdir(path.parent)) == names and os.lstat(ack).st_ino == inode
    assert ack.name in caplog.text and ("not checked: OSError" in caplog.text) is (kind == "lstat error")

    ack.rename(tmp_path / "aside")
    ed._prune(tmp_path, pool, "2026-10-01")
    assert pool == {} and path.read_bytes() == data and len(recovered(tmp_path)) == present


@pytest.mark.parametrize("folder", ["absent", "file"])
def test_only_a_missing_name_means_no_acknowledgement(tmp_path, caplog, folder):
    pool, path, data = aged(tmp_path)
    path.parent.rmdir()
    if folder == "file":  # ENOTDIR is not ENOENT
        path.parent.write_bytes(b"")

    ed._prune(tmp_path, pool, "2026-10-01")

    if folder == "absent":
        assert pool == {} and path.read_bytes() == data and "republish" not in caplog.text
    else:
        assert kept(pool) and "not checked: NotADirectoryError" in caplog.text


def test_a_stale_acknowledgement_never_clears_a_later_failure(tmp_path, monkeypatch):
    pool, path, data = aged(tmp_path)
    path.write_bytes(data)
    ack, fsync, failed = acknowledge(path), os.fsync, []

    def sync(fd):
        if os.path.samestat(os.fstat(fd), os.stat(path)):
            failed.append(fd)
            raise OSError(errno.EIO, "sync failed")
        fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync)
        ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and failed == [] and "archive_unsynced" not in pool["APP"] and ack.is_dir()

    path.unlink()  # the name is lost
    ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and not path.exists() and ack.is_dir()

    ack.rmdir()  # the operator clears it, and only then does the sync fail
    path.write_bytes(data)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync)
        ed._prune(tmp_path, pool, "2026-10-01")
    assert len(failed) == 1
    path.unlink()
    for _attempt in range(2):
        pool = json.loads(ed._dump(pool))  # as the next run reads it
        ed._prune(tmp_path, pool, "2026-10-01")
        assert kept(pool) and pool["APP"]["archive_unsynced"] == [accession(1)] and not path.exists()

    acknowledge(path)  # made after that failure
    ed._prune(tmp_path, pool, "2026-10-01")
    assert pool == {} and path.read_bytes() == data and os.listdir(path.parent) == [path.name]


@pytest.mark.parametrize("where", ["disclosures", "disclosure_recovery"])
def test_a_mkdir_error_on_an_existing_directory_keeps_the_pool(tmp_path, monkeypatch, caplog, where):
    """mkdir(exist_ok=True) hides EIO when the directory is there."""
    pool, path, data = aged(tmp_path)
    folder = tmp_path / where
    folder.mkdir(exist_ok=True)
    earlier = folder / "earlier.json"
    earlier.write_bytes(b"earlier\n")
    if where == "disclosure_recovery":
        path.write_bytes(data)  # reused, so a recovery copy is due

    def files():
        return {p: (p.stat().st_ino, p.read_bytes()) for p in tmp_path.rglob("*") if p.is_file()}

    before = files()
    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", failing(errno.EIO, os.mkdir, folder))
        ed._prune(tmp_path, pool, "2026-10-01")
    assert kept(pool) and "archive_unsynced" not in pool["APP"] and files() == before
    assert f"archive {path.name} failed (OSError)" in caplog.text

    ed._prune(tmp_path, pool, "2026-10-01")
    after = files()
    [new] = set(after) - set(before)
    assert pool == {} and path.read_bytes() == data == new.read_bytes() and new.parent == folder
    assert {p: after[p] for p in before} == before


@pytest.mark.parametrize("where", ["archive", "raced", "recovery"])
def test_a_temporary_name_that_stays_keeps_the_pool(tmp_path, monkeypatch, caplog, where):
    """It may be a writable second name of the file just published."""
    pool, path, data = aged(tmp_path)
    link = os.link

    def late(source, target, **kwargs):
        path.write_bytes(data)
        return link(source, target, **kwargs)

    if where == "recovery":
        path.write_bytes(data)
    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", stuck(os.unlink))
        if where == "raced":
            patch.setattr(os, "link", late)
        ed._prune(tmp_path, pool, "2026-10-01")

    left = {p: p.stat().st_ino for p in [*path.parent.iterdir(), *recovered(tmp_path)]}
    [alias] = [p for p in left if p.name.startswith(".")]
    assert kept(pool) and "archive_unsynced" not in pool["APP"]
    assert len(left) == (3 if where == "recovery" else 2) and all(p.read_bytes() == data for p in left)
    assert alias.stat().st_nlink == (1 if where == "raced" else 2)
    assert alias.name in caplog.text and f"archive {path.name} failed (OSError)" in caplog.text

    ed._prune(tmp_path, pool, "2026-10-01")  # temporary names can be removed again

    [copy] = set(recovered(tmp_path)) - set(left)
    assert pool == {} and copy.read_bytes() == data and copy.stat().st_nlink == 1  # shares no leftover's data
    assert {p: p.stat().st_ino for p in left} == left and all(p.read_bytes() == data for p in left)


def test_a_lasting_cleanup_failure_never_releases_the_disclosure(tmp_path, monkeypatch):
    pool, path, data = aged(tmp_path)
    monkeypatch.setattr(os, "unlink", stuck(os.unlink))

    for _attempt in range(3):  # the archive first, then its recovery copies
        ed._prune(tmp_path, pool, "2026-10-01")
        assert kept(pool) and path.read_bytes() == data


def test_a_failed_archive_sync_is_remembered_across_runs(tmp_path, monkeypatch):
    """Saved before the later reads, one of which kills the first run here; the
    issuer's other filing is archived as usual."""
    root = ed.root_dir(tmp_path / "state")
    pool, path, data = aged(root)
    pool["APP"]["disclosures"].append({"adsh": accession(2), "file_date": "2026-09-01"})
    stored = root / "pool.json"
    stored.write_text(json.dumps({"candidates": pool, "sec_days": {}, "sics": {}}), encoding="utf-8")
    path.write_bytes(data)
    fsync = os.fsync

    def sync(fd):
        if os.path.samestat(os.fstat(fd), os.stat(path)):
            raise OSError(errno.EIO, "sync failed")
        fsync(fd)

    def candidates():
        return json.loads(stored.read_text(encoding="utf-8"))["candidates"]

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", sync)
        patch.setattr(ed, "trading_pool", failing(errno.EIO))
        with pytest.raises(OSError):
            run(tmp_path)
    for _attempt in range(2):
        assert kept(candidates()) and candidates()["APP"]["archive_unsynced"] == [accession(1)]
        assert (path.parent / f"{accession(2)}.APP.json").exists() and path.read_bytes() == data
        run(tmp_path)

    path.rename(root / "suspect.json")
    run(tmp_path)
    assert kept(candidates()) and candidates()["APP"]["archive_unsynced"] == [accession(1)] and not path.exists()

    acknowledge(path)
    run(tmp_path)
    assert candidates() == {} and path.read_bytes() == data
    assert not (root / "disclosure_recovery").exists()


def test_a_healthy_matching_archive_is_synced_and_released_at_once(tmp_path):
    pool, path, data = aged(tmp_path)
    path.write_bytes(data)
    inode = path.stat().st_ino

    ed._prune(tmp_path, pool, "2026-10-01")

    assert pool == {} and path.stat().st_ino == inode and path.read_bytes() == data
    assert os.listdir(path.parent) == [path.name] and len(recovered(tmp_path)) == 1


@pytest.mark.parametrize("origin", ["marker lost", "supplied"])
def test_an_archive_of_unknown_durability_is_released_only_with_a_new_copy(tmp_path, monkeypatch, caplog, origin):
    """C8: a file whose writeback failed can read back and sync from the page
    cache, and nothing need have recorded it: the run that saw the error died
    before saving pool.json, or another program wrote the file."""
    root = ed.root_dir(tmp_path / "state")
    pool, path, data = aged(root)
    stored = root / "pool.json"
    stored.write_text(json.dumps({"candidates": pool, "sec_days": {}, "sics": {}}), encoding="utf-8")
    before, fsync, write, failures = stored.read_bytes(), os.fsync, ed.atomic_write, [errno.EIO]

    def sync(fd):
        if failures and path.exists() and os.path.samestat(os.fstat(fd), os.stat(path)):
            raise OSError(failures.pop(), "sync failed")
        fsync(fd)

    def killed(target, content):
        if target == stored:
            assert accession(1) in json.loads(content)["candidates"]["APP"]["archive_unsynced"]
            raise KeyboardInterrupt
        return write(target, content)

    if origin == "supplied":
        path.write_bytes(data)
    else:
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", sync)
            patch.setattr(ed, "atomic_write", killed)
            with pytest.raises(KeyboardInterrupt):
                run(tmp_path)
        assert failures == [] and path.read_bytes() == data
    assert stored.read_bytes() == before and recovered(root) == []  # nothing says the file is suspect
    inode = path.stat().st_ino

    with caplog.at_level("INFO", logger="pipeline.earnings_discovery"):
        run(tmp_path)

    assert json.loads(stored.read_text(encoding="utf-8"))["candidates"] == {}
    [copy] = recovered(root)
    assert re.fullmatch(re.escape(f"{accession(1)}.APP.") + r"[0-9a-f]{32}\.json", copy.name)
    assert f"disclosure_recovery/{copy.name}" in caplog.text
    assert path.stat().st_ino == inode != copy.stat().st_ino and path.read_bytes() == data
    path.write_bytes(b"\0" * len(data))  # what the disk held all along
    assert copy.read_bytes() == data and copy.is_file() and not copy.is_symlink()

    run(tmp_path)  # nothing is owed any more
    assert recovered(root) == [copy]


@pytest.mark.parametrize("step", [
    "write", "link", "taken", "replaced", "damaged", "read",
    "sync temporary", "sync copy", "sync folder", "sync root",
])
def test_a_failed_recovery_copy_keeps_the_pool_and_leaves_no_debris(tmp_path, monkeypatch, caplog, step):
    pool, path, data = aged(tmp_path)
    path.write_bytes(data)
    inode, folder = path.stat().st_ino, tmp_path / "disclosure_recovery"
    folder.mkdir()
    earlier = folder / f"{accession(1)}.APP.{'0' * 32}.json"
    earlier.write_bytes(data)  # an equal copy of an earlier run is no proof either
    opener, link, fsync, foreign, reached = os.open, os.link, os.fsync, [], []

    def reading(target, *args, **kwargs):
        name = Path(target)
        if step == "read" and name.parent == folder and not name.name.startswith("."):
            reached.append(step)
            raise OSError(errno.EIO, "read failed")
        return opener(target, *args, **kwargs)

    def linking(source, target, **kwargs):
        assert target.parent == folder and not target.exists()  # the archive is there: never linked again
        if step == "link":
            reached.append(step)
            raise OSError(errno.ENOSPC, "disk full")
        if step == "taken":
            foreign.append(target)
            target.write_bytes(data)
        link(source, target, **kwargs)
        if step == "replaced":
            foreign.append(target)
            target.unlink()
            target.write_bytes(data)
        elif step == "damaged":
            reached.append(step)
            target.write_bytes(b"damaged")

    def sync(fd):
        opened = os.fstat(fd)
        if os.path.samestat(opened, os.stat(folder)):
            kind = "sync folder"
        elif os.path.samestat(opened, os.stat(tmp_path)):
            kind = "sync root" if len(recovered(tmp_path)) > 1 else "archive"
        else:
            name = next((p.name for p in recovered(tmp_path) if os.path.samestat(opened, os.stat(p))), None)
            kind = "archive" if name is None else "sync temporary" if name.startswith(".") else "sync copy"
        if kind == step:
            reached.append(step)
            raise OSError(errno.EIO, "sync failed")
        fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", reading)
        patch.setattr(os, "link", linking)
        patch.setattr(os, "fsync", sync)
        if step == "write":
            patch.setattr(os, "fdopen", lambda fd, mode: reached.append(step) or ShortWriter(io.FileIO(fd, mode)))
        for attempt in (1, 2):  # a lasting fault piles nothing up
            caplog.clear()
            ed._prune(tmp_path, pool, "2026-10-01")
            assert kept(pool) and "archive_unsynced" not in pool["APP"]  # the archive itself synced
            assert len(foreign or reached) == attempt
            assert recovered(tmp_path) == sorted([earlier, *foreign])  # only our own file is removed
            assert f"recovery copy of archive {path.name} failed (" in caplog.text
    assert path.stat().st_ino == inode and path.read_bytes() == data

    ed._prune(tmp_path, pool, "2026-10-01")

    [copy] = set(recovered(tmp_path)) - {earlier, *foreign}
    assert pool == {} and copy.read_bytes() == data and copy.stat().st_ino != inode
    assert all(p.read_bytes() == data for p in [path, earlier, *foreign])


def test_a_replay_after_the_recovery_copy_adds_another_and_keeps_the_first(tmp_path):
    pool, path, data = aged(tmp_path)
    path.write_bytes(data)
    replayed = json.loads(json.dumps(pool))  # pool.json, had the run died before saving it

    ed._prune(tmp_path, pool, "2026-10-01")
    [first] = recovered(tmp_path)
    inode = first.stat().st_ino
    ed._prune(tmp_path, replayed, "2026-10-01")

    assert pool == replayed == {} and len(recovered(tmp_path)) == 2
    assert first.stat().st_ino == inode and {p.read_bytes() for p in recovered(tmp_path)} == {data}


def test_only_a_reused_archive_needs_the_recovery_directory(tmp_path):
    pool, path, data = aged(tmp_path)
    replayed = json.loads(json.dumps(pool))
    blocker = tmp_path / "disclosure_recovery"
    blocker.write_text("not a directory", encoding="utf-8")

    ed._prune(tmp_path, pool, "2026-10-01")
    ed._prune(tmp_path, replayed, "2026-10-01")
    assert pool == {} and path.read_bytes() == data and kept(replayed)

    blocker.unlink()
    ed._prune(tmp_path, replayed, "2026-10-01")
    assert replayed == {} and [p.read_bytes() for p in recovered(tmp_path)] == [data]


@pytest.mark.parametrize("raced", [False, True])
@pytest.mark.parametrize("kind", ["different", "longer", "fifo", "directory", "symlink"])
def test_an_archive_that_does_not_match_is_never_synced(tmp_path, monkeypatch, kind, raced):
    pool, path, data = aged(tmp_path)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes(data)
    fsync, link, synced, temporary = os.fsync, os.link, [], []

    def occupy():
        if kind == "fifo":
            os.mkfifo(path)
        elif kind == "directory":
            path.mkdir()
        elif kind == "symlink":
            path.symlink_to(elsewhere)
        else:
            path.write_bytes(data + b"\n" if kind == "longer" else b"another record\n")

    def late(source, target, **kwargs):
        temporary.append(os.stat(source).st_ino)
        occupy()
        return link(source, target, **kwargs)

    def sync(fd):
        synced.append(os.fstat(fd).st_ino)
        fsync(fd)

    if raced:
        monkeypatch.setattr(os, "link", late)
    else:
        occupy()
    monkeypatch.setattr(os, "fsync", sync)

    ed._prune(tmp_path, pool, "2026-10-01")

    assert kept(pool) and os.listdir(path.parent) == [path.name]
    assert len(temporary) == raced and synced == temporary  # our own temporary file, nothing else
    assert not (tmp_path / "disclosure_recovery").exists()


@pytest.mark.parametrize("followed", [True, False])  # D10 still pending, or no follow-up at all
@pytest.mark.parametrize("live,status", [
    (None, None),  # priced for a calendar lead only
    ("2026-10-01", "done"),  # exactly 35 days old: still followed
    ("2026-11-03", "following"),
])
def test_a_published_record_stays_frozen_until_a_full_run_retries_it(
        tmp_path, monkeypatch, caplog, live, status, followed):
    """The host was off for weeks and the first run back publishes the archive
    but fails to sync its directory, while the issuer is priced for something else."""
    old, other = "0001751008-26-000001", "0001751008-26-000002"
    get = sec_get([hit(old, file_date="2026-09-30")] + ([hit(other, file_date=live)] if live else []))
    data, starts = {"SPY": series(price=500.0), "APP": series({"2026-10-14": (1.10, 1.0)})}, []

    def batch(symbols, start, **kwargs):  # only bars from ``start``, as the real read
        starts.append(start.date())
        return {s: pd.DataFrame([(pd.Timestamp(d), c, v) for d, (c, v) in data[s].items()
                                 if d >= start.date().isoformat()], columns=["Date", "Close", "Volume"])
                for s in symbols}, []

    monkeypatch.setattr(alpaca_bars, "fetch_daily_bars_batch", batch)
    root = ed.root_dir(tmp_path / "state")
    path = root / "disclosures" / f"{old}.APP.json"
    fsync, failures = os.fsync, [errno.EIO]

    def sync(fd):
        if failures and path.exists() and os.path.samestat(os.fstat(fd), os.stat(path.parent)):
            raise OSError(failures.pop(), "sync failed")
        fsync(fd)

    def held():
        row = json.loads((root / "pool.json").read_text(encoding="utf-8"))["candidates"]["APP"]
        return {d["adsh"]: d for d in row["disclosures"]}

    run(tmp_path, get=get, prices=followed, now=datetime(2026, 10, 2, 13, tzinfo=timezone.utc))
    before = held()[old]
    if followed:
        assert (before["followup"]["d1"], before["followup"]["checkpoints"]["D10"]) == ("2026-10-01", "pending")
    else:
        assert "followup" not in before
    assert not path.exists()
    if live is None:
        calendar(monkeypatch, [["APP", "AppLovin Corp", pd.Timestamp("2026-11-06"), "AMC"]])
    monkeypatch.setattr(os, "fsync", sync)
    starts.clear()

    back = run(tmp_path, get=get, prices=True)

    assert failures == [] and f"archive {path.name} failed (OSError)" in caplog.text
    assert back["coverage"]["prices"]["priced"] == 1  # bars that reach the old filing's D10 were there
    assert starts == [date.fromisoformat(live or TODAY.isoformat()) - timedelta(days=ed.PRICE_HISTORY_DAYS)]
    assert held()[old] == before
    if live:
        assert held()[other]["followup"]["status"] == status
    published, inode = path.read_bytes(), path.stat().st_ino
    assert json.loads(published)["disclosure"] == before and recovered(root) == []

    run(tmp_path, get=get, prices=True, now=NOW + timedelta(hours=1))

    assert set(held()) == ({other} if live else set())
    assert path.read_bytes() == published and path.stat().st_ino == inode
    assert os.listdir(path.parent) == [path.name] and "differs" not in caplog.text
    assert [p.read_bytes() for p in recovered(root)] == [published]


def test_a_publisher_citation_is_not_a_company_mention():
    companies = ed.Companies({64040: ("S&P Global Inc.", ["SPGI"])})

    assert ed.find_mentions("S&P Global Manufacturing PMI rose to 52.", companies) == {}
    assert ed.find_mentions("$SPGI rallied.", companies) == {"SPGI": "SPGI"}
    assert ed.find_mentions("S&P Global (NYSE: SPGI) reported.", companies) == {"SPGI": "SPGI"}


def test_a_calendar_timed_disclosure_is_not_looked_up():
    pool = lookup_pool(1, leads={"2026-11-04": {"timing": "AMC"}})

    assert ed.enrich_acceptance(pool, LATER.date(), LATER, AGENT, None)["wanted"] == 0


@pytest.mark.parametrize("unread,status", [((), "unavailable"), (("BBB",), "partial")])
def test_missing_prices_are_counted_by_cause(tmp_path, monkeypatch, unread, status):
    calendar(monkeypatch, [[s, s, pd.Timestamp("2026-11-06"), "AMC"] for s in ("AAA", "BBB")])
    quotes(monkeypatch, {"SPY": series(price=500.0), "AAA": series()}, unread=unread)

    prices = run(tmp_path, prices=True)["coverage"]["prices"]

    assert (prices["status"], prices["priced"], prices["requested"]) == (status, 1, 2)
    assert (prices["outage"], prices["unavailable"]) == ((1, 0) if unread else (0, 1))
    assert "1/2" in ed.digest_lines(tmp_path / "state", TODAY)[-1]


def test_a_worse_rerun_keeps_the_days_record(tmp_path, monkeypatch):
    quotes(monkeypatch, {"SPY": series(price=500.0), "APP": series()})
    run(tmp_path, get=sec_get([hit(FIRST)]), prices=True)
    path = ed.root_dir(tmp_path / "state") / "snapshots" / "2026-11-05.json"
    before, lines = path.read_text(), ed.digest_lines(tmp_path / "state", TODAY)
    quotes(monkeypatch, {})  # prices gone, everything else answers

    worse = run(tmp_path, get=sec_get([hit(FIRST), hit("0000000010-26-000001", 10, "AAA")]), prices=True,
                now=NOW + timedelta(hours=1))

    assert worse["coverage"]["prices"]["status"] == "failed"
    assert path.read_text() == before and ed.digest_lines(tmp_path / "state", TODAY) == lines
    pool = json.loads((ed.root_dir(tmp_path / "state") / "pool.json").read_text())
    assert "AAA" in pool["candidates"]  # what it did see is not lost


def recorded(tmp_path):
    """The paths of a first good run's snapshot and report."""
    run(tmp_path, get=sec_get([hit(FIRST)]))
    root = ed.root_dir(tmp_path / "state")
    return root / "snapshots" / "2026-11-05.json", root / "reports" / "2026-11-05.json"


def changed(tmp_path, **kwargs):
    return run(tmp_path, get=sec_get([hit(FIRST), hit("0000000010-26-000001", 10, "AAA")]), **kwargs)


ARCHIVED = "2026-11-05.2026-11-05T13:00:00Z"


def test_a_stat_error_does_not_let_a_worse_rerun_replace_the_snapshot(tmp_path, monkeypatch):
    """Path.exists() reads a stat EIO as absent on Python 3.14; the snapshot was
    then neither compared nor archived."""
    path, report = recorded(tmp_path)
    before = path.read_bytes(), report.read_bytes()
    monkeypatch.setattr(os, "stat", failing(errno.EIO, os.stat, path))

    worse = run(tmp_path, get=sec_get(fail_days={"2026-11-04"}), now=NOW + timedelta(hours=1))

    assert worse["coverage"]["sec"]["status"] == "partial"
    assert (path.read_bytes(), report.read_bytes()) == before
    assert os.listdir(path.parent) == [path.name]


def test_a_report_that_cannot_be_checked_gets_no_placeholder(tmp_path, monkeypatch):
    _path, report = recorded(tmp_path)
    before = report.read_bytes()
    monkeypatch.setattr(os, "stat", failing(errno.EIO, os.stat, report))
    monkeypatch.setattr(ed, "fetch_calendar", failing(errno.EIO))  # the run ends early

    with pytest.raises(OSError):
        run(tmp_path)

    assert report.read_bytes() == before


def test_changed_reruns_with_one_timestamp_keep_every_revision(tmp_path):
    path, report = recorded(tmp_path)
    first = path.read_bytes()
    changed(tmp_path)
    second = path.read_bytes()

    run(tmp_path, get=sec_get([hit(FIRST), hit("0000000011-26-000001", 11, "BBB")]))

    archive = path.parent / "archive"
    assert len({first, second, path.read_bytes()}) == 3
    assert {p.name: p.read_bytes() for p in archive.iterdir()} == {
        f"{ARCHIVED}.json": first, f"{ARCHIVED}.2.json": second}
    assert "BBB" in report.read_text(encoding="utf-8")


def test_a_snapshot_read_error_stops_the_run_and_a_retry_archives_it(tmp_path, monkeypatch):
    path, report = recorded(tmp_path)
    before = path.read_bytes(), report.read_bytes()

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", failing(errno.EIO, os.open, path))
        with pytest.raises(OSError):
            changed(tmp_path, now=NOW + timedelta(hours=1))
    assert (path.read_bytes(), report.read_bytes()) == before
    assert os.listdir(path.parent) == [path.name]
    assert "AAA" in json.loads((path.parent.parent / "pool.json").read_text())["candidates"]

    changed(tmp_path, now=NOW + timedelta(hours=2))
    assert (path.parent / "archive" / f"{ARCHIVED}.json").read_bytes() == before[0] != path.read_bytes()


@pytest.mark.parametrize("name", ["snapshots/2026-11-05.json", "pool.json"])
def test_a_file_that_vanishes_after_it_was_opened_is_not_absent(tmp_path, monkeypatch, name):
    path, report = recorded(tmp_path)
    root = path.parent.parent
    target, load = root / name, json.load
    before = path.read_bytes(), report.read_bytes(), target.read_bytes()

    def gone(handle, **kwargs):
        if str(getattr(handle, "name", "")) == str(target):
            raise FileNotFoundError(errno.ENOENT, "stale handle")
        return load(handle, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(json, "load", gone)
        with pytest.raises(FileNotFoundError):  # a worse run: taken as the first, it would replace the record
            run(tmp_path, get=sec_get(fail_days={"2026-11-04"}), now=NOW + timedelta(hours=1))

    assert (path.read_bytes(), report.read_bytes(), target.read_bytes()) == before  # target: the one unread
    assert os.listdir(path.parent) == [path.name]


@pytest.mark.parametrize("damage", [
    lambda record: b"{broken", lambda record: b"\xff", lambda record: b"[]",
    lambda record: json.dumps({**record, "coverage": {}}).encode(),
    lambda record: json.dumps({**record, "observed_at": "../../../escaped"}).encode(),
    lambda record: json.dumps({**record, "observed_at": None}).encode(),
    lambda record: json.dumps({**record, "observed_at": "2026-99-99T99:99:99Z"}).encode(),
    lambda record: json.dumps({**record, "observed_at": "2026-02-30T12:00:00Z"}).encode(),
    lambda record: json.dumps({**record, "observed_at": "2026-07-01T24:00:00Z"}).encode(),
    lambda record: json.dumps({**record, "schema": 2}).encode(),
    lambda record: json.dumps({**record, "schema": True}).encode(),
    lambda record: json.dumps({key: value for key, value in record.items() if key != "schema"}).encode(),
])
def test_a_malformed_snapshot_is_left_as_it_is(tmp_path, damage):
    path, report = recorded(tmp_path)
    path.write_bytes(damage(json.loads(path.read_text(encoding="utf-8"))))
    before = path.read_bytes(), report.read_bytes()

    with pytest.raises(ValueError):
        changed(tmp_path, now=NOW + timedelta(hours=1))

    assert (path.read_bytes(), report.read_bytes()) == before
    assert os.listdir(path.parent) == [path.name]


@pytest.mark.parametrize("step", ["link", "sync archive", "sync snapshots", "replace"])
def test_a_failed_snapshot_publication_loses_nothing_and_is_retried(tmp_path, monkeypatch, step):
    path, report = recorded(tmp_path)
    before = path.read_bytes(), report.read_bytes()
    archive, replace = path.parent / "archive", os.replace

    def full(source, target):
        if str(target) == str(path):
            raise OSError(errno.ENOSPC, "disk full")
        replace(source, target)

    with monkeypatch.context() as patch:
        if step == "link":
            patch.setattr(os, "link", failing(errno.EPERM))
        elif step == "replace":
            patch.setattr(os, "replace", full)
        else:
            patch.setattr(ed, "_sync_dir", failing(errno.EIO, ed._sync_dir,
                                                   archive if step == "sync archive" else path.parent))
        with pytest.raises(OSError):
            changed(tmp_path, now=NOW + timedelta(hours=1))
    assert (path.read_bytes(), report.read_bytes()) == before
    assert sorted(os.listdir(path.parent)) == [path.name, "archive"]

    changed(tmp_path, now=NOW + timedelta(hours=2))

    assert "AAA" in {c["symbol"] for c in json.loads(path.read_text(encoding="utf-8"))["candidates"]}
    assert {p.name: p.read_bytes() for p in archive.iterdir()} == {f"{ARCHIVED}.json": before[0]}


def test_a_mkdir_error_on_an_existing_snapshot_archive_stops_the_run(tmp_path, monkeypatch):
    path, report = recorded(tmp_path)
    archive = path.parent / "archive"
    archive.mkdir()
    (archive / "earlier.json").write_bytes(b"earlier\n")
    before = path.read_bytes(), report.read_bytes()

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", failing(errno.EIO, os.mkdir, archive))
        with pytest.raises(OSError):
            changed(tmp_path, now=NOW + timedelta(hours=1))
    assert (path.read_bytes(), report.read_bytes()) == before
    assert os.listdir(archive) == ["earlier.json"]

    changed(tmp_path, now=NOW + timedelta(hours=2))
    assert path.read_bytes() != before[0] and "AAA" in report.read_text(encoding="utf-8")
    assert {p.name: p.read_bytes() for p in archive.iterdir()} == {
        "earlier.json": b"earlier\n", f"{ARCHIVED}.json": before[0]}


def test_duplicate_filings_rank_on_the_one_that_broke_out_and_fresh_leaders_lead():
    companies = ed.Companies({10: ("Alpha", ["AAA"]), 11: ("Beta", ["BBB"])})
    pool = {}
    items = [{"symbol": s, "adsh": a, "file_date": d, "url": "u"}
             for s, a, d in (("AAA", "a1", "2026-10-26"), ("BBB", "b1", "2026-11-03"), ("BBB", "b2", "2026-11-04"))]
    ed.merge(pool, companies, [], items, [], TODAY, "t", True)
    for symbol in pool:
        pool[symbol]["disclosures"][0]["followup"] = {"breakout": True}
    pool["AAA"]["avg_dollar_volume"] = 1e10

    ranked = ed.prioritise(pool, {}, set(), TODAY)

    assert [(c["symbol"], c["tier"]) for c in ranked] == [("BBB", 1), ("AAA", 1)]
    assert ranked[0]["disclosure"]["adsh"] == "b1"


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


def lark_slot(tmp_path, monkeypatch):
    """A scheduled us slot with the trades channel: ``(config, slot, sent,
    summary prompts)``."""
    from pipeline import trade_monitor

    config = PipelineConfig(state_dir=tmp_path / "state",
                            lark_trades_webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/abc")
    sent, prompts = [], []
    monkeypatch.setattr(trade_monitor, "make_trades_sender", lambda c: lambda title, text: sent.append(text))
    monkeypatch.setattr(research_digest, "_run_summary", lambda p: prompts.append(p) or '{"macro": "", "tickers": []}')
    monkeypatch.setenv(news_feed.SEC_USER_AGENT_ENV, AGENT)
    config.macro_brief_dir.mkdir(parents=True)
    (config.macro_brief_dir / "2026-11-05.us.md").write_text("## Surprises & Watchlist\nRates.\n")
    slot = orchestrator.Orchestrator(config, "us", registry=(), runner=lambda *a, **k: None, clock=lambda: NOW)
    slot.scheduled = True
    return config, slot, sent, prompts


def test_the_watchdog_waits_for_the_slot_that_is_still_discovering(tmp_path, monkeypatch):
    config, slot, sent, prompts = lark_slot(tmp_path, monkeypatch)
    mark = research_digest._pending_dir(config) / "us_2026-11-05"
    seen = []

    def discover(*args, **kwargs):
        seen.append((mark.exists(), research_digest.retry_pending(config, TODAY), mark.exists()))
        ed._write_report(ed.root_dir(config.state_dir), TODAY, "t", ["🔎 财报发现 APP"])

    monkeypatch.setattr(ed, "run", discover)

    slot._send_research_digest()

    assert seen == [(True, 0, True)]  # the watchdog neither sent nor dropped the mark
    assert len(sent) == 1 and sent[0].endswith("🔎 财报发现 APP") and len(prompts) == 1
    assert not mark.exists()
    assert research_digest.retry_pending(config, TODAY) == 0 and len(sent) == 1


def test_a_slot_that_finds_the_digest_claimed_leaves_it_for_the_retry(tmp_path, monkeypatch):
    config, slot, sent, _prompts = lark_slot(tmp_path, monkeypatch)
    monkeypatch.setattr(ed, "run", lambda *a, **k: None)

    with research_digest.claim_slot(config, "us", TODAY):
        assert research_digest.claim_slot(config, "us", TODAY) is None
        with research_digest.claim_slot(config, "cn", TODAY), research_digest.claim_slot(config, "cn", TODAY):
            pass  # cn takes no claim
        slot._send_research_digest()
        assert not sent

    assert research_digest.retry_pending(config, TODAY) == 1 and len(sent) == 1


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

    loaded = []
    monkeypatch.setattr(orchestrator, "_load_repo_dotenv", lambda: loaded.append(True))  # never the real .env

    assert ed.main(["--state-dir", str(tmp_path / "live" / "x")]) == 2
    assert loaded == [True]
    assert "outside the live state dir" in capsys.readouterr().err

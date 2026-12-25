"""Verified price tape — specs/price-tape.md."""

from datetime import date

import pytest

from pipeline import price_tape as pt

BARS = [(date(2026, 10, d), c) for d, c in ((27, 93.74), (28, 95.53), (29, 92.07), (30, 65.76))] + [
    (date(2026, 11, 2), 59.97), (date(2026, 11, 3), 60.55)]  # INTC, measured


@pytest.mark.unit
def test_rows_stop_before_as_of_and_carry_daily_moves():
    rows = pt.tape_rows(BARS, date(2026, 11, 3), "INTC")  # the 11-03 brief: no 11-03 bar (partial / look-ahead)
    assert [r[0] for r in rows][-1] == date(2026, 11, 2)
    assert rows[0][2] is None and rows[-1][2] == pytest.approx(-8.80, abs=0.01)


@pytest.mark.unit
def test_render_flags_large_recent_moves_and_states_the_rules():
    text = pt.render_tape("INTC", date(2026, 11, 3), fetch=lambda t: BARS)
    assert "| 2026-11-02 | 59.97 | -8.80% ⚠ |" in text and "| 2026-10-30 | 65.76 | -28.58% ⚠ |" in text
    assert "| 2026-10-28 | 95.53 | +1.91% |" in text
    assert "never contradict them" in text and "driver unverified" in text and "[price tape]" in text
    judge = pt.render_tape("INTC", date(2026, 11, 3), fetch=lambda t: BARS, for_writer=False)
    assert "-8.80% ⚠" in judge and "Large recent moves" in judge
    assert "FIRST searches" not in judge and "never contradict" not in judge  # facts only for the judge
    quiet = pt.render_tape("X", date(2026, 10, 30), fetch=lambda t: [(date(2026, 10, d), 100 + d / 10) for d in (27, 28, 29)])
    assert quiet != pt.UNAVAILABLE and "⚠" not in quiet and "Large recent moves" not in quiet


@pytest.mark.unit
def test_only_the_last_three_sessions_are_flagged():
    bars = [(date(2026, 10, 1), 100.0), (date(2026, 10, 2), 110.0)] + [(date(2026, 10, d), 110.0) for d in range(5, 9)]
    text = pt.render_tape("X", date(2026, 10, 9), fetch=lambda t: bars)
    assert text != pt.UNAVAILABLE and "⚠" not in text and "+10.00%" in text  # +10% is 4 sessions back


@pytest.mark.unit
@pytest.mark.parametrize("fetch", [lambda t: (_ for _ in ()).throw(RuntimeError("down")), lambda t: [], lambda t: BARS[:1]])
def test_unavailable_tape_never_raises(fetch):
    assert pt.render_tape("INTC", date(2026, 11, 3), fetch=fetch) == pt.UNAVAILABLE


@pytest.mark.unit
def test_bad_closes_are_ignored():
    bars = [(date(2026, 10, 27), float("nan")), (date(2026, 10, 28), 0.0), (date(2026, 10, 29), 10.0), (date(2026, 10, 30), 11.0)]
    assert [r[0] for r in pt.tape_rows(bars, date(2026, 11, 2), "X")] == [date(2026, 10, 29), date(2026, 10, 30)]


@pytest.mark.unit
def test_the_collector_prompt_carries_the_tape(monkeypatch):
    from pipeline.ticker_collector import render_ticker_prompt

    text = render_ticker_prompt(date(2026, 11, 3), "INTC", "us", "claude-deep-search", "seed",
                                price_tape=pt.render_tape("INTC", date(2026, 11, 3), fetch=lambda t: BARS))
    assert "# Verified price tape" in text and "-8.80% ⚠" in text and "{{" not in text
    assert "Verified price tape cites `[price tape]`" in text
    assert "Numbers must come from your searches or, for past closes and daily moves, the Verified price tape" in text
    bare = render_ticker_prompt(date(2026, 11, 3), "INTC", "us", "g", "seed")
    assert pt.UNAVAILABLE in bare and "[price tape]" not in bare and "{{" not in bare  # nothing to cite
    assert "Numbers must come from your searches, not memory" in bare


@pytest.mark.unit
def test_the_evaluator_gets_the_tape_before_as_of_and_the_severity_rule(monkeypatch, tmp_path):
    from pipeline import evaluator as ev

    seen = {}
    monkeypatch.setattr(pt, "fetch_daily_closes", lambda ticker: seen.setdefault("ticker", ticker) and BARS)

    from pipeline.contracts.briefs import TickerBriefMeta

    prompt = ev.build_eval_prompt("ticker", TickerBriefMeta.model_construct(
        ticker="INTC", as_of_date=date(2026, 11, 3), catalyst_score=3.0, session="us"),
        "BRIEF", price_tape=pt.render_tape("INTC", date(2026, 11, 3)))
    assert seen == {"ticker": "INTC"}  # the brief's ticker
    assert "VERIFIED PRICE TAPE" in prompt and "-8.80% ⚠" in prompt and "2026-11-03 |" not in prompt
    assert "'minor' flag when you verified the claim itself elsewhere" in prompt
    assert "contradicts the tape" in prompt
    assert "VERIFIED PRICE TAPE" not in ev.build_eval_prompt("ticker", TickerBriefMeta.model_construct(
        ticker="INTC", as_of_date=date(2026, 11, 3), catalyst_score=3.0, session="us"), "BRIEF")


@pytest.mark.unit
def test_collect_one_builds_the_tape_for_the_jobs_ticker_and_as_of(monkeypatch, tmp_path):
    import pipeline.ticker_collector as tc

    calls, prompts = [], []
    monkeypatch.setattr(tc.price_tape_module, "render_tape", lambda t, d: calls.append((t, d)) or f"TAPE {t} {d}")
    monkeypatch.setattr(tc, "render_ticker_prompt",
                        lambda *a, price_tape=None, **k: prompts.append(price_tape) or "prompt")
    monkeypatch.setattr(tc, "_generate_validated", lambda *a, **k: (_ for _ in ()).throw(tc.CollectorError("stop")))
    monkeypatch.setattr(tc, "resolve_jobs", lambda *a, **k: ([tc.TickerJob("INTC")], None))
    monkeypatch.setattr(tc, "_emit_collect_funnel", lambda *a, **k: None)
    tc.collect_all("us", "2026-11-03", backend="claude", runner=lambda *a, **k: "",
                   brief_dir=tmp_path / "b", pool_dir=tmp_path / "p")
    assert calls == [("INTC", date(2026, 11, 3))] and prompts == ["TAPE INTC 2026-11-03"]


@pytest.mark.unit
def test_an_unavailable_tape_leaves_the_evaluator_to_its_own_checks(tmp_path, capsys):
    from pipeline import evaluator as ev
    from tests.test_evaluator import FakeRunner, judgment, ticker_text, write_brief

    brief = write_brief(tmp_path / "ticker_briefs" / "NVDA", "2026-08-03.md", ticker_text())
    runner = FakeRunner(judgment())
    assert ev.evaluate_brief(brief, runner=runner) == ev.EXIT_OK  # the offline fixture: no tape
    prompt = runner.prompts[0]
    assert "VERIFIED PRICE TAPE" not in prompt and "do not search for them" not in prompt
    assert "contradicts the tape" not in prompt and "'major' coverage" not in prompt
    assert "price tape unavailable for NVDA" in capsys.readouterr().err
    import json

    report = json.loads(brief.with_name("2026-08-03.eval.json").read_text())
    assert report["price_tape_newest"] is None and report["price_tape_sha256"] is None


@pytest.mark.unit
@pytest.mark.parametrize(("as_of", "available"), [
    (date(2026, 11, 3), True),    # Tue: newest 11-02 (Mon) is the previous session
    (date(2026, 11, 4), False),   # Wed: Tuesday 11-03 missing for the ticker (and maybe its whole market)
    (date(2026, 11, 9), False),   # next Mon: Fri 11-06 missing
])
def test_the_tape_must_reach_the_previous_session(as_of, available):
    text = pt.render_tape("INTC", as_of, fetch=lambda t: BARS[:-1])  # through 11-02
    assert (text != pt.UNAVAILABLE) is available


@pytest.mark.unit
def test_weekends_are_not_missing_sessions():
    friday = [(date(2026, 10, d), 100.0 + d) for d in (28, 29, 30)]
    assert pt.previous_session(date(2026, 11, 2), "INTC") == date(2026, 10, 30)
    assert pt.previous_session(date(2026, 11, 2), "600256.SS") == date(2026, 10, 30)
    assert pt.render_tape("INTC", date(2026, 11, 2), fetch=lambda t: friday) != pt.UNAVAILABLE  # Monday's brief
    assert pt.render_tape("INTC", date(2026, 11, 1), fetch=lambda t: friday) != pt.UNAVAILABLE  # a Sunday as_of


def _around_thanksgiving(*skip):
    """Closes 100, 101, … over the weekdays 11-20..11-27, without ``skip``."""
    days = [date(2026, 11, d) for d in (20, 23, 24, 25, 26, 27)]
    return [(d, 100.0 + i) for i, d in enumerate(days) if d not in skip]


@pytest.mark.unit
def test_another_exchange_does_not_follow_the_nyse():
    """Toronto traded on 11-26: without that bar the tape is a session short."""
    short = _around_thanksgiving(date(2026, 11, 26), date(2026, 11, 27))
    assert pt.render_tape("SHOP", date(2026, 11, 27), fetch=lambda t: short) != pt.UNAVAILABLE
    assert pt.render_tape("SHOP.TO", date(2026, 11, 27), fetch=lambda t: short) == pt.UNAVAILABLE
    full = pt.render_tape("SHOP.TO", date(2026, 11, 30), fetch=lambda t: _around_thanksgiving())
    assert "| 2026-11-27 | 105.00 | +0.96% |" in full


@pytest.mark.unit
def test_a_nyse_holiday_is_not_a_missing_session():
    """11-27 and 12-28 follow a holiday: until 2026-12-25 neither had a tape."""
    holiday = date(2026, 11, 26)
    friday = pt.render_tape("INTC", date(2026, 11, 27), fetch=lambda t: _around_thanksgiving(holiday))
    assert "| 2026-11-25 | 103.00 | +0.98% |" in friday
    # The session after the holiday carries its change: no session lies between.
    monday = pt.render_tape("INTC", date(2026, 11, 30), fetch=lambda t: _around_thanksgiving(holiday))
    assert "| 2026-11-27 | 105.00 | +1.94% |" in monday
    # A session missing next to the holiday is still missing.
    short = _around_thanksgiving(holiday, date(2026, 11, 25))
    assert pt.render_tape("INTC", date(2026, 11, 27), fetch=lambda t: short) == pt.UNAVAILABLE


@pytest.mark.unit
def test_cn_and_hk_tapes_do_not_follow_the_nyse():
    """Their exchanges traded on Thanksgiving."""
    bars = _around_thanksgiving(date(2026, 11, 26))
    for ticker in ("600256.SS", "000001.SZ", "0700.HK"):
        assert pt.previous_session(date(2026, 11, 27), ticker) == date(2026, 11, 26)
        assert pt.render_tape(ticker, date(2026, 11, 27), fetch=lambda t: bars) == pt.UNAVAILABLE
        assert "| 2026-11-27 | 105.00 | — |" in pt.render_tape(ticker, date(2026, 11, 30), fetch=lambda t: bars)


@pytest.mark.unit
def test_a_mainland_or_hong_kong_holiday_is_not_a_missing_session():
    """Until 2026-12-26 the first brief after one had no tape."""
    bars = [(date(2026, 12, d), 100.0 + d) for d in (22, 23, 24)]
    monday = date(2026, 12, 28)  # Hong Kong had closed on Friday for Christmas, the mainland had not
    assert "| 2026-12-24 | 124.00 | +0.81% |" in pt.render_tape("0981.HK", monday, fetch=lambda t: bars)
    assert pt.render_tape("688981.SS", monday, fetch=lambda t: bars) == pt.UNAVAILABLE
    # The move across Lunar New Year is one session's.
    around = [(date(2027, 2, 3), 99.0), (date(2027, 2, 4), 100.0), (date(2027, 2, 15), 110.0)]
    assert "| 2027-02-15 | 110.00 | +10.00% ⚠ |" in pt.render_tape(
        "688981.SS", date(2027, 2, 16), fetch=lambda t: around)
    assert "| 2027-02-15 | 110.00 | — |" in pt.render_tape("0981.HK", date(2027, 2, 16), fetch=lambda t: around)


@pytest.mark.unit
def test_a_session_listed_without_a_close_is_still_missing_from_the_tape():
    # Measured 2026-11-05 00:28 Shanghai: 000001.SS and 600256.SS both listed
    # 11-04 with a NaN close — the market and the ticker lagging together.
    nan_last = BARS + [(date(2026, 11, 4), float("nan"))]
    assert pt.render_tape("600256.SS", date(2026, 11, 5), fetch=lambda t: nan_last) == pt.UNAVAILABLE


@pytest.mark.unit
def test_no_change_is_computed_across_a_gap_inside_the_window():
    bars = [(date(2026, 10, 27), 100.0), (date(2026, 10, 28), float("nan")), (date(2026, 10, 29), 110.0),
            (date(2026, 10, 30), 111.0)]
    text = pt.render_tape("X", date(2026, 11, 2), fetch=lambda t: bars)
    assert "| 2026-10-29 | 110.00 | — |" in text and "+10.00%" not in text and "⚠" not in text
    assert "| 2026-10-30 | 111.00 | +0.91% |" in text


@pytest.mark.unit
def test_the_evaluator_always_accepts_price_tape_citations():
    from pipeline import evaluator as ev
    from pipeline.contracts.briefs import TickerBriefMeta

    prompt = ev.build_eval_prompt("ticker", TickerBriefMeta.model_construct(
        ticker="INTC", as_of_date=date(2026, 11, 3), catalyst_score=3.0, session="us"), "BRIEF")  # no tape
    assert "`[price tape]` is market data" in prompt and "never a missing-URL or fabrication flag" in prompt


@pytest.mark.unit
def test_macro_evaluations_keep_their_citation_rules():
    from pipeline import evaluator as ev
    from pipeline.contracts.briefs import MacroBriefMeta

    prompt = ev.build_eval_prompt("macro", MacroBriefMeta.model_construct(
        as_of_date=date(2026, 11, 3), session="us"), "BRIEF")
    assert "[price tape]" not in prompt and "PRICE TAPE" not in prompt
    assert "a URL that contradicts or does not contain the\n   claim is a 'major' flag" in prompt


@pytest.mark.unit
def test_closes_compared_with_a_price_paid_refuse_any_split():
    import pandas as pd

    days = pd.to_datetime([f"2026-10-{d}" for d in (27, 28, 29, 30)])
    frame = pd.DataFrame({"Close": [100.0, 101.0, 25.5, 25.0], "Stock Splits": [0.0, 0.0, 4.0, 0.0]}, index=days)
    with pytest.raises(ValueError, match="split"):
        pt.closes_from_history("X", frame)
    frame["Stock Splits"] = 0.0
    assert pt.closes_from_history("X", frame) == [
        (date(2026, 10, d), c) for d, c in ((27, 100.0), (28, 101.0), (29, 25.5), (30, 25.0))]


@pytest.mark.unit
def test_the_evaluator_still_searches_moves_outside_the_tape():
    from pipeline import evaluator as ev
    from pipeline.contracts.briefs import TickerBriefMeta

    prompt = ev.build_eval_prompt("ticker", TickerBriefMeta.model_construct(
        ticker="INTC", as_of_date=date(2026, 11, 3), catalyst_score=3.0, session="us"), "BRIEF",
        price_tape="| 2026-11-02 | 59.97 | -8.80% ⚠ |")
    assert "Pre-market,\nafter-hours, intraday and 2026-11-03-session moves are not in the tape" in prompt


@pytest.mark.unit
def test_the_warning_coverage_rule_binds_only_a_brief_whose_writer_had_a_tape():
    from pipeline import evaluator as ev
    from pipeline.contracts.briefs import TickerBriefMeta

    meta = TickerBriefMeta.model_construct(ticker="INTC", as_of_date=date(2026, 11, 3), catalyst_score=3.0, session="us")
    tape = pt.render_tape("INTC", date(2026, 11, 3), fetch=lambda t: BARS, for_writer=False)
    with_tape = ev.build_eval_prompt("ticker", meta, "closed at 59.97 [price tape]", price_tape=tape)
    assert "neither explains nor marks 'driver unverified' is a 'major' coverage" in with_tape
    for spelling in ("[Price Tape]", "[ price  tape ]", "[PRICE TAPE](tape)"):
        prompt = ev.build_eval_prompt("ticker", meta, f"closed at 59.97 {spelling}", price_tape=tape)
        assert "is a 'major' coverage" in prompt, spelling
    # The collector read no tape (e.g. a NaN cn close), the evaluator later did.
    without = ev.build_eval_prompt("ticker", meta, "closed at 59.97 [Src](https://x)", price_tape=tape)
    assert "writer had no tape" in without and "'major' coverage" not in without
    assert "contradicts the tape" in without and "'major' factual_accuracy flag" in without


@pytest.mark.unit
def test_the_tape_read_does_not_eat_the_backend_window(monkeypatch, tmp_path):
    import pipeline.ticker_collector as tc

    clock = [100.0]
    seen = {}
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock[0])

    def slow_tape(t, d):
        clock[0] += 50  # a slow market-data read
        return pt.UNAVAILABLE

    def capture(runner, *a, **k):
        seen.update(runner.keywords)
        raise tc.CollectorError("stop")

    monkeypatch.setattr(tc.price_tape_module, "render_tape", slow_tape)
    monkeypatch.setattr(tc, "_generate_validated", capture)
    tc.collect_one(tc.TickerJob("INTC"), as_of=date(2026, 11, 3), session="us", backend="claude", force=False,
                   runner=lambda *a, **k: "", brief_dir=tmp_path, log_path=tmp_path / "log.csv",
                   job_window=300.0, aggregate_deadline=10_000.0)
    assert seen == {"timeout": 300.0, "deadline": 150.0 + 300.0}  # measured after the read


@pytest.mark.unit
def test_newest_session_reads_the_rendered_tape():
    assert pt.newest_session(pt.render_tape("INTC", date(2026, 11, 3), fetch=lambda t: BARS)) == date(2026, 11, 2)
    assert pt.newest_session(pt.UNAVAILABLE) is None


@pytest.mark.unit
def test_the_tape_digest_covers_the_closes_not_the_rules():
    writer = pt.render_tape("INTC", date(2026, 11, 3), fetch=lambda t: BARS)
    judge = pt.render_tape("INTC", date(2026, 11, 3), fetch=lambda t: BARS, for_writer=False)
    revised = pt.render_tape("INTC", date(2026, 11, 3), fetch=lambda t: BARS[:-2] + [(date(2026, 11, 2), 59.98)])
    assert pt.tape_digest(writer) == pt.tape_digest(judge) != pt.tape_digest(revised)
    assert pt.tape_digest(pt.UNAVAILABLE) is None


@pytest.mark.unit
def test_no_change_is_computed_across_a_weekday_without_a_bar():
    bars = [(date(2026, 10, 27), 100.0), (date(2026, 10, 28), 100.0), (date(2026, 10, 30), 108.0)]  # 10-29 absent
    text = pt.render_tape("X", date(2026, 11, 2), fetch=lambda t: bars)
    assert "| 2026-10-30 | 108.00 | — |" in text and "⚠" not in text and "+8.00%" not in text
    weekend = [(date(2026, 10, 30), 100.0), (date(2026, 11, 2), 108.0)]  # Fri -> Mon is one session
    assert "| 2026-11-02 | 108.00 | +8.00% ⚠ |" in pt.render_tape("X", date(2026, 11, 3), fetch=lambda t: weekend)


@pytest.mark.unit
def test_sub_unit_closes_keep_their_precision_and_the_mark_follows_the_shown_change():
    cheap = [(date(2026, 10, 29), 0.3450), (date(2026, 10, 30), 0.3625)]
    text = pt.render_tape("X.HK", date(2026, 11, 2), fetch=lambda t: cheap)
    assert "| 2026-10-29 | 0.3450 |" in text and "| 2026-10-30 | 0.3625 |" in text
    edge = [(date(2026, 10, 29), 100.0), (date(2026, 10, 30), 104.9996)]  # +4.9996% shows as +5.00%
    assert "| 2026-10-30 | 105.00 | +5.00% ⚠ |" in pt.render_tape("X", date(2026, 11, 2), fetch=lambda t: edge)

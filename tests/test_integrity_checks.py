"""Deterministic integrity checks under subscription-exit (offline).

- specs/price-tape.md P4: ``[price tape]`` claims in ticker briefs are
  cross-checked against the verified tape the writer saw.
- specs/pool-builder.md R6: a nomination must re-score every current
  non-core member.

Neither gate runs when the mode is off.
"""

import json
from datetime import date, timedelta

import pytest

from pipeline import pool_builder, price_tape, ticker_collector
from tests.test_pool_builder import (
    FRIDAY,
    RUN_DATE,
    FakeFetcher,
    FakeRunner as PoolRunner,
    nomination_json,
    nominee,
    prior_opportunity,
    prior_watch,
    read_written_pool,
    write_core,
    write_prior_pool,
)
from tests.test_ticker_collector import FakeBackend, make_ticker_brief, write_pool

AS_OF = date(2026, 12, 21)  # Monday; the tape ends Friday 2026-12-18
EXIT = ("TRADINGAGENTS_LLM_ROUTING", "subscription-exit")


def nvda_bars():
    closes = [90.10, 91.00, 92.50, 93.00, 94.20, 95.00, 94.10, 93.47, 92.32]
    day, bars = date(2026, 12, 8), []
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        bars.append((day, close))
        day += timedelta(days=1)
    return bars


@pytest.fixture
def tape():
    rendered = price_tape.render_tape("NVDA", AS_OF, fetch=lambda _t: nvda_bars())
    assert rendered != price_tape.UNAVAILABLE
    return rendered


def friday_change(tape_text):
    return price_tape.parse_tape(tape_text)[date(2026, 12, 18)][1]


# ---------------------------------------------------------------------------
# P4 — tape claims
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_parse_tape_reads_the_rows_the_writer_saw(tape):
    rows = price_tape.parse_tape(tape)
    assert rows[date(2026, 12, 18)][0] == 92.32
    assert friday_change(tape) == pytest.approx(-1.23, abs=0.005)
    assert price_tape.parse_tape(price_tape.UNAVAILABLE) == {}


@pytest.mark.unit
def test_matching_claims_pass(tape):
    change = friday_change(tape)
    body = (f"NVDA slipped (2026-12-18 close 92.32, {change:+.2f}%) [price tape] after "
            "(2026-12-17 close 93.47) [Price Tape]; AMD closed at 192.32 per Reuters "
            "[Reuters](https://example.com/amd).")
    assert price_tape.tape_claim_errors(body, tape) == []


@pytest.mark.unit
def test_well_formed_comma_grouped_close_still_matches():
    tape = "| 2026-12-18 | 1,092.32 | -1.23% |"
    assert price_tape.tape_claim_errors("(2026-12-18 close 1,092.32) [price tape]", tape) == []
    assert price_tape.tape_claim_errors("(2026-12-18 close 1092.32) [price tape]", tape) == []


@pytest.mark.unit
def test_wrong_close_192_vs_92_is_rejected(tape):
    body = f"NVDA fell (2026-12-18 close 192.32, {friday_change(tape):+.2f}%) [price tape]."
    (error,) = price_tape.tape_claim_errors(body, tape)
    assert "close 192.32 does not match the verified tape (92.32)" in error


@pytest.mark.unit
@pytest.mark.parametrize("claim, fragment", [
    ("(2026-12-18 close 92.32, +1.23%) [price tape]", "change +1.23% does not match"),
    ("(2026-11-03 close 92.32) [price tape]", "not in the verified tape"),  # stale period
    ("(2026-12-21 close 92.32) [price tape]", "not in the verified tape"),  # as_of itself: no look-ahead
    ("(2026-12-08 close 90.10, +0.50%) [price tape]", "shows no daily change"),  # first row has none
    ("(2026-12-18 close 92.3) [price tape]", "does not match"),  # fewer decimals than shown
    ("NVDA closed at 92.32 [price tape]", "must close a claim written exactly as"),  # free prose
    ("(2026-02-30 close 92.32) [price tape]", "not a valid calendar date"),  # no crash
    ("(2026-13-01 close 92.32) [price tape]", "not a valid calendar date"),
    ("(2026-12-18 close 9,2.32) [price tape]", "not a well-formed number"),  # never a false match
    ("(2026-12-18 close 92,.32) [price tape]", "not a well-formed number"),
])
def test_bad_or_loose_claims_are_rejected(tape, claim, fragment):
    errors = price_tape.tape_claim_errors(f"Context: {claim}.", tape)
    assert any(fragment in error for error in errors), errors


@pytest.mark.unit
def test_no_tape_means_no_verification_and_no_tape_citation():
    prose = "NVDA closed at 192.32 on 2026-12-18 [Src](https://example.com/x)."
    assert price_tape.tape_claim_errors(prose, price_tape.UNAVAILABLE) == []  # nothing fabricated
    errors = price_tape.tape_claim_errors("(2026-12-18 close 92.32) [price tape]", price_tape.UNAVAILABLE)
    assert errors == ["brief cites [price tape] but no verified price tape was provided — cite a URL instead"]


def brief_with(claim, generator):
    text = make_ticker_brief(date_str=AS_OF.isoformat(), generator=generator,
                             generated_at="2026-12-21T12:00:00Z")
    return text.replace("## Risks\n\n", f"## Risks\n\nNVDA {claim}. ", 1)


@pytest.fixture
def ticker_env(tmp_path, monkeypatch, tape):
    brief_dir, pool_dir = tmp_path / "ticker_briefs", tmp_path / "pools"
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TRADINGAGENTS_TICKER_BRIEF_DIR", str(brief_dir))
    monkeypatch.setenv("TRADINGAGENTS_POOL_DIR", str(pool_dir))
    monkeypatch.setenv("TRADINGAGENTS_COLLECT_BACKEND", "claude")
    write_pool(pool_dir, date_str=AS_OF.isoformat(), core=("NVDA",), opportunity=())
    monkeypatch.setattr(ticker_collector.price_tape_module, "render_tape", lambda *a, **k: tape)
    return brief_dir


@pytest.mark.unit
def test_exit_mode_collector_retries_a_wrong_tape_figure(ticker_env, tape, monkeypatch):
    monkeypatch.setenv(*EXIT)
    change = f"{friday_change(tape):+.2f}%"
    generator = "codex-chatgpt-deep-search"
    fake = FakeBackend({"NVDA": [brief_with(f"(2026-12-18 close 192.32, {change}) [price tape]", generator),
                                 brief_with(f"(2026-12-18 close 92.32, {change}) [price tape]", generator)]})
    summary = ticker_collector.collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 1 and summary.outcomes[0].attempts == 2
    first_prompt, retry_prompt = fake.prompts_for("NVDA")
    assert price_tape.TAPE_CLAIM_FORMAT in first_prompt  # the narrow format is requested
    assert "only right after such a claim" in first_prompt  # never on other commentary
    assert "close 192.32 does not match the verified tape (92.32)" in retry_prompt
    written = (ticker_env / "NVDA" / f"{AS_OF.isoformat()}.md").read_text(encoding="utf-8")
    assert "close 92.32" in written and "192.32" not in written


@pytest.mark.unit
def test_mode_off_adds_no_tape_gate(ticker_env):
    fake = FakeBackend({"NVDA": [brief_with("(2026-12-18 close 192.32) [price tape]", "claude-deep-search")]})
    summary = ticker_collector.collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 1 and summary.outcomes[0].attempts == 1
    assert price_tape.TAPE_CLAIM_FORMAT not in fake.prompts_for("NVDA")[0]
    assert "only right after such a claim" not in fake.prompts_for("NVDA")[0]


# ---------------------------------------------------------------------------
# R6 — full prior-member coverage on nominations
# ---------------------------------------------------------------------------


def nominee_entries(*tickers):
    return pool_builder.parse_nominations(nomination_json(*(nominee(t) for t in tickers)))


@pytest.mark.unit
def test_coverage_errors_name_every_omitted_member_case_insensitively():
    assert pool_builder.coverage_errors(nominee_entries("avgo", "MRVL"), ["AVGO", "MRVL"]) == []
    (error,) = pool_builder.coverage_errors([], ["AVGO", "MRVL", "AVGO"])
    assert error.startswith("omitted current pool members AVGO, MRVL")
    assert pool_builder.coverage_errors([], []) == []  # nothing to cover: an empty list is fine


@pytest.mark.unit
def test_nominate_retries_an_incomplete_list_then_degrades(tmp_path):
    cache = tmp_path / "cache.json"
    runner = PoolRunner([nomination_json(), nomination_json(nominee("AVGO"), nominee("MRVL"), nominee("NEW"))])
    entries, _backend = pool_builder.nominate(runner, "claude", "prompt", cache, required=["AVGO", "MRVL"])
    assert [e.ticker for e in entries] == ["AVGO", "MRVL", "NEW"]
    assert "omitted current pool members AVGO, MRVL" in runner.calls[1][1]
    partial = PoolRunner([nomination_json(nominee("AVGO"))] * 2)
    with pytest.raises(pool_builder.NominationError, match="omitted current pool members MRVL"):
        pool_builder.nominate(partial, "claude", "prompt", tmp_path / "other.json", force=True,
                              required=["AVGO", "MRVL"])


@pytest.fixture
def exit_pool_dir(tmp_path, monkeypatch):
    directory = tmp_path / "pools"
    directory.mkdir()
    monkeypatch.setenv(pool_builder.POOL_DIR_ENV, str(directory))
    monkeypatch.setenv("TRADINGAGENTS_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TRADINGAGENTS_COLLECT_BACKEND", "claude")
    write_core(directory, [{"ticker": "NVDA"}])
    # NVDA was an opportunity member and is now core: never required.
    write_prior_pool(directory, FRIDAY.isoformat(),
                     opportunity=[prior_opportunity("AVGO"), prior_opportunity("NVDA")],
                     watch=[prior_watch("MRVL")])
    return directory


@pytest.mark.unit
def test_exit_mode_build_requires_non_core_members_only(exit_pool_dir, monkeypatch):
    monkeypatch.setenv(*EXIT)
    runner = PoolRunner([nomination_json(),  # silent empty list: rejected
                         nomination_json(nominee("AVGO"), nominee("MRVL"))])
    pool_builder.build_pool("us", as_of=RUN_DATE, runner=runner, fetch_ohlcv=FakeFetcher())
    first_prompt, retry_prompt = runner.calls[0][1], runner.calls[1][1]
    assert pool_builder.COVERAGE_RULE in first_prompt
    assert "omitted current pool members AVGO, MRVL —" in retry_prompt  # NVDA (core) not demanded
    pool = read_written_pool(exit_pool_dir)
    assert not pool.carried_forward and pool.generator == "codex-chatgpt-deep-search"
    cache = json.loads(pool_builder.nomination_cache_path(exit_pool_dir, "us", RUN_DATE).read_text())
    assert cache["route"] == "subscription-exit"


@pytest.mark.unit
def test_exit_mode_omissions_after_retry_carry_the_pool_forward(exit_pool_dir, monkeypatch):
    monkeypatch.setenv(*EXIT)
    runner = PoolRunner([nomination_json(nominee("AVGO"))] * 2)
    pool_builder.build_pool("us", as_of=RUN_DATE, runner=runner, fetch_ohlcv=FakeFetcher())
    pool = read_written_pool(exit_pool_dir)
    assert pool.carried_forward  # nothing silently decays: the R4 path, before publication
    assert {e.ticker for e in pool.watch} == {"MRVL"}


@pytest.mark.unit
def test_mode_off_keeps_omission_as_decay_and_ignores_exit_caches(exit_pool_dir, monkeypatch):
    runner = PoolRunner([nomination_json()])
    pool_builder.build_pool("us", as_of=RUN_DATE, runner=runner, fetch_ohlcv=FakeFetcher())
    assert len(runner.calls) == 1 and pool_builder.COVERAGE_RULE not in runner.calls[0][1]
    assert not read_written_pool(exit_pool_dir).carried_forward
    # A cache searched under subscription-exit is never reused off-mode
    # (its generator would be misattributed) — and vice versa.
    cache = pool_builder.nomination_cache_path(exit_pool_dir, "us", RUN_DATE)
    cache.write_text(json.dumps({"backend": "claude", "route": "subscription-exit", "nominations": []}))
    assert pool_builder._read_cached_nominations(cache) is None
    monkeypatch.setenv(*EXIT)
    assert pool_builder._read_cached_nominations(cache) == ([], "claude")

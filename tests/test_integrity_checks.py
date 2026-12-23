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
    # The real renderer on fixture market data: prompts carry the actual tape block.
    monkeypatch.setattr(ticker_collector.price_tape_module, "fetch_daily_closes", lambda _t, **_k: nvda_bars())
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


LOOSE_PROMPT_CITATION = f"cites `{price_tape.TAPE_CITATION}`"  # the default prompt's citation rule


@pytest.mark.unit
def test_full_prompt_states_one_tape_citation_rule_per_mode(ticker_env, monkeypatch):
    """The complete ticker prompt on a real rendered tape with a ⚠ move:
    exit mode carries only the strict format, default mode only the loose
    one; tape facts and the big-move duty are in both."""
    bars = nvda_bars()
    bars[-1] = (bars[-1][0], 86.00)  # Friday 93.47 -> 86.00: -7.99% ⚠
    monkeypatch.setattr(ticker_collector.price_tape_module, "fetch_daily_closes", lambda _t, **_k: bars)
    prompts = {}
    for mode, generator in (("default", "claude-deep-search"), ("exit", "codex-chatgpt-deep-search")):
        if mode == "exit":
            monkeypatch.setenv(*EXIT)
        fake = FakeBackend({"NVDA": [brief_with("(2026-12-18 close 86.00) [price tape]", generator)]})
        summary = ticker_collector.collect_all("us", as_of=AS_OF, runner=fake, force=True)
        assert summary.outcomes[0].attempts == 1
        prompts[mode] = fake.prompts_for("NVDA")[0]
    for prompt in prompts.values():
        assert price_tape.parse_tape(prompt)[date(2026, 12, 18)] == (86.00, pytest.approx(-7.99, abs=0.005))
        assert "| 2026-12-18 | 86.00 | -7.99% ⚠ |" in prompt
        assert "⚠ Large recent moves: 2026-12-18 (-7.99%)." in prompt
        assert "Spend your FIRST searches on the ⚠ sessions" in prompt
        assert "never contradict them" in prompt
    default, strict = prompts["default"], prompts["exit"]
    assert price_tape.WRITER_CITATION_RULE in default and LOOSE_PROMPT_CITATION in default
    assert price_tape.STRICT_WRITER_CITATION_RULE not in default and price_tape.TAPE_CLAIM_FORMAT not in default
    assert price_tape.STRICT_WRITER_CITATION_RULE in strict and "only right after such a claim" in strict
    assert price_tape.WRITER_CITATION_RULE not in strict and LOOSE_PROMPT_CITATION not in strict
    assert "Cite a close or move taken from this tape as" not in strict


@pytest.mark.unit
def test_evaluator_tape_block_is_unchanged_by_the_strict_option(tape):
    judge = price_tape.render_tape("NVDA", AS_OF, fetch=lambda _t: nvda_bars(), for_writer=False)
    assert judge == price_tape.render_tape("NVDA", AS_OF, fetch=lambda _t: nvda_bars(), for_writer=False,
                                           strict_claims=True)
    assert price_tape.TAPE_CITATION not in judge
    assert price_tape.WRITER_CITATION_RULE in tape  # default writer block keeps its wording


# ---------------------------------------------------------------------------
# R6 — full prior-member coverage on nominations
# ---------------------------------------------------------------------------


def nominee_entries(*tickers):
    return pool_builder.parse_nominations(nomination_json(*(nominee(t) for t in tickers)))


@pytest.mark.unit
def test_coverage_errors_require_the_verbatim_ticker_the_lifecycle_keys_on():
    assert pool_builder.coverage_errors(nominee_entries("AVGO", "MRVL", "NEW"), ["AVGO", "MRVL"]) == []
    (error,) = pool_builder.coverage_errors([], ["AVGO", "MRVL", "AVGO"])
    assert error.startswith("omitted current pool members AVGO, MRVL")
    # A case/whitespace variant does not cover the member and is itself an error.
    omitted, variant = pool_builder.coverage_errors(nominee_entries("avgo", "MRVL"), ["AVGO", "MRVL"])
    assert omitted.startswith("omitted current pool members AVGO —") and "'avgo'" in variant
    (variant,) = pool_builder.coverage_errors(nominee_entries("AVGO", "AVGO ", "MRVL"), ["AVGO", "MRVL"])
    assert variant.startswith("variant spellings 'AVGO ' of current pool members")  # even beside the exact one
    # Nothing to cover (regular mode): no check at all, variants included.
    assert pool_builder.coverage_errors([], []) == []
    assert pool_builder.coverage_errors(nominee_entries("avgo"), []) == []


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


def assert_single_verbatim_members(pool):
    tickers = [e.ticker for e in (*pool.opportunity, *pool.watch, *pool.removed)]
    assert all(t == t.strip().upper() for t in tickers), tickers  # no variant became a candidate
    assert tickers.count("AVGO") <= 1 and tickers.count("MRVL") <= 1  # no duplicate


@pytest.mark.unit
@pytest.mark.parametrize("first, variant", [
    ([nominee("avgo"), nominee("MRVL")], "'avgo'"),  # lowercase
    ([nominee("AVGO "), nominee("MRVL")], "'AVGO '"),  # trailing whitespace
    ([nominee("AVGO"), nominee(" AVGO"), nominee("MRVL")], "' AVGO'"),  # beside the exact spelling
])
def test_exit_mode_variant_spelling_is_retried_then_the_exact_list_is_published(
        exit_pool_dir, monkeypatch, first, variant):
    monkeypatch.setenv(*EXIT)
    runner = PoolRunner([nomination_json(*first), nomination_json(nominee("AVGO"), nominee("MRVL"))])
    pool_builder.build_pool("us", as_of=RUN_DATE, runner=runner, fetch_ohlcv=FakeFetcher())
    assert len(runner.calls) == 2 and f"variant spellings {variant}" in runner.calls[1][1]
    pool = read_written_pool(exit_pool_dir)
    assert not pool.carried_forward
    assert_single_verbatim_members(pool)
    cache = json.loads(pool_builder.nomination_cache_path(exit_pool_dir, "us", RUN_DATE).read_text())
    assert [row["ticker"] for row in cache["nominations"]] == ["AVGO", "MRVL"]


@pytest.mark.unit
def test_exit_mode_variant_after_retry_carries_the_pool_forward(exit_pool_dir, monkeypatch):
    monkeypatch.setenv(*EXIT)
    runner = PoolRunner([nomination_json(nominee("avgo"), nominee("MRVL "))] * 2)
    pool_builder.build_pool("us", as_of=RUN_DATE, runner=runner, fetch_ohlcv=FakeFetcher())
    pool = read_written_pool(exit_pool_dir)
    assert pool.carried_forward  # no silent decay of AVGO/MRVL, no 'avgo' candidate
    assert "AVGO" in {e.ticker for e in pool.opportunity} and {e.ticker for e in pool.watch} == {"MRVL"}
    assert_single_verbatim_members(pool)


@pytest.mark.unit
def test_exit_mode_cached_variant_is_never_reused(exit_pool_dir, monkeypatch):
    monkeypatch.setenv(*EXIT)
    cache = pool_builder.nomination_cache_path(exit_pool_dir, "us", RUN_DATE)
    cache.parent.mkdir(parents=True, exist_ok=True)
    rows = [e.model_dump(mode="json") for e in nominee_entries("AVGO", "avgo", "MRVL")]
    cache.write_text(json.dumps({"backend": "claude", "route": "subscription-exit", "nominations": rows}))
    runner = PoolRunner([nomination_json(nominee("AVGO"), nominee("MRVL"))])
    pool_builder.build_pool("us", as_of=RUN_DATE, runner=runner, fetch_ohlcv=FakeFetcher())
    assert len(runner.calls) == 1  # the variant cache forced a fresh search
    assert_single_verbatim_members(read_written_pool(exit_pool_dir))
    assert [row["ticker"] for row in json.loads(cache.read_text())["nominations"]] == ["AVGO", "MRVL"]


ORIGINAL_MEMBER_LINES = (
    "Current opportunity members (re-score each on today's evidence; a member you\n"
    "omit is treated as decaying):\n"
)


@pytest.mark.unit
@pytest.mark.parametrize("exit_mode", [False, True])
def test_nomination_prompt_states_one_omission_rule_per_mode(
        exit_pool_dir, monkeypatch, exit_mode):
    if exit_mode:
        monkeypatch.setenv(*EXIT)
    runner = PoolRunner([nomination_json(nominee("AVGO"), nominee("MRVL"))])
    pool_builder.build_pool("us", as_of=RUN_DATE, runner=runner, fetch_ohlcv=FakeFetcher())
    prompt = runner.calls[0][1]
    assert "AVGO" in prompt and "MRVL" in prompt and "{{" not in prompt
    if exit_mode:  # R6: omission is rejected, never "decaying"
        assert pool_builder.COVERAGE_RULE in prompt
        assert "decaying" not in prompt and "a member you" not in prompt
        assert "(re-score each on today's evidence):\n" in prompt
    else:  # the default prompt is the original text, byte for byte
        assert ORIGINAL_MEMBER_LINES in prompt and pool_builder.COVERAGE_RULE not in prompt


@pytest.mark.unit
@pytest.mark.parametrize("require_coverage", [False, True])
def test_render_nomination_prompt_omission_wording(require_coverage):
    prompt = pool_builder.render_nomination_prompt(
        RUN_DATE, "us", [], [], [], require_coverage=require_coverage)
    assert (ORIGINAL_MEMBER_LINES in prompt) is not require_coverage
    assert ("decaying" in prompt) is not require_coverage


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

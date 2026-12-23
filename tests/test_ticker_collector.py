"""Ticker collector behavior (specs/ticker-brief-collector.md R1–R7, AC1–AC4).

Fully offline: the backend subprocess boundary (``claude -p`` / ``codex exec``)
is exercised only through injected fakes or a monkeypatched ``subprocess.run``;
pool files and ``core.<session>.yaml`` are tmp-path fixtures.
"""

import json
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import ticker_collector
from pipeline.common import TemplateError, sha256_file
from pipeline.contracts import briefs
from pipeline.contracts.base import ContractError
from pipeline.ticker_collector import (
    NO_SEED_BLOCK,
    SEED_HEADER,
    CollectorError,
    NoTickersError,
    collect_all,
    main,
    render_ticker_prompt,
)
from tests.claude_envelopes import claude_envelope

DATE = "2026-08-08"
AS_OF = date(2026, 8, 8)
#: The collector clock (= make_ticker_brief's default generated_at).
FIXED_NOW = datetime(2026, 8, 8, 12, 40, tzinfo=timezone.utc)

# ---------------------------------------------------------------------------
# Fixtures & fakes
# ---------------------------------------------------------------------------


class StepClock:
    """The collector's ``generated_at`` clock: queued instants first, then
    :data:`FIXED_NOW` (keeps byte-for-byte comparisons meaningful)."""

    def __init__(self):
        self.queue = []
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.queue.pop(0) if self.queue else FIXED_NOW


@pytest.fixture(autouse=True)
def collector_clock(monkeypatch):
    clock = StepClock()
    monkeypatch.setattr(ticker_collector, "utc_now", clock)
    return clock


def make_ticker_brief(
    *,
    ticker="NVDA",
    date_str=DATE,
    session="us",
    generator="claude-deep-search",
    generated_at="2026-08-08T12:40:00Z",
    n_urls=6,
    sources_count=None,
    catalyst_score=7.5,
    catalyst_type="earnings",
    catalyst_window="2026-08-27",
    words_per_section=90,
    titles=briefs.TICKER_SECTIONS,
):
    """A contract-valid ticker brief (or an invalid one via the knobs)."""
    if sources_count is None:
        sources_count = n_urls
    citations = " ".join(f"[Src](https://example.com/{ticker}/src{i})" for i in range(n_urls))
    blocks = []
    for i, title in enumerate(titles):
        content = ("filler " * words_per_section).strip()
        if i == 0:
            content += " " + citations
        blocks.append(f"## {title}\n\n{content}\n")
    return (
        "---\n"
        f"as_of_date: {date_str}\n"
        f"ticker: {ticker}\n"
        f"session: {session}\n"
        f"generated_at: {generated_at}\n"
        f"generator: {generator}\n"
        f"sources_count: {sources_count}\n"
        f"catalyst_score: {catalyst_score}\n"
        f"catalyst_type: {catalyst_type}\n"
        f"catalyst_window: {catalyst_window}\n"
        "---\n\n"
        + "\n".join(blocks)
        + "\n**Impact**: bullish — strong dated catalyst inside two weeks.\n"
    )


def write_pool(
    pool_dir,
    *,
    date_str=DATE,
    session="us",
    core=("NVDA",),
    opportunity=(("AVGO", "earnings", "AI capex ramp into the Sep 4 print"),),
):
    """A contract-valid pool file for the session/date."""
    payload = {
        "as_of_date": date_str,
        "session": session,
        "generated_at": f"{date_str}T12:31:00Z",
        "generator": "claude-deep-search",
        "core": [{"ticker": t, "note": "holding"} for t in core],
        "opportunity": [
            {
                "ticker": t,
                "score": 7.5,
                "catalyst_type": ct,
                "rationale": rationale,
                "citations": ["https://example.com/nomination"],
                "entered_on": date_str,
                "low_score_streak": 0,
                "gate_fail_streak": 0,
                "technical": {"gate": "pass"},
            }
            for (t, ct, rationale) in opportunity
        ],
        "watch": [],
        "removed": [],
    }
    path = Path(pool_dir) / session / f"{date_str}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class FakeBackend:
    """Injected in place of the backend subprocess: replays queued per-ticker
    outputs (an Exception instance raises) and tracks max in-flight calls so
    the concurrency cap is observable (AC1)."""

    def __init__(self, outputs, delay=0.0):
        self.outputs = {ticker: list(seq) for ticker, seq in outputs.items()}
        self.delay = delay
        self.calls = []  # (backend, ticker, prompt)
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def prompts_for(self, ticker):
        return [prompt for _backend, t, prompt in self.calls if t == ticker]

    def __call__(self, backend, prompt):
        ticker = re.search(r"^ticker: (\S+)$", prompt, re.MULTILINE).group(1)
        with self._lock:
            self.calls.append((backend, ticker, prompt))
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                time.sleep(self.delay)
            result = self.outputs[ticker].pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        finally:
            with self._lock:
                self.in_flight -= 1


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    brief_dir = tmp_path / "ticker_briefs"
    pool_dir = tmp_path / "pools"
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TRADINGAGENTS_TICKER_BRIEF_DIR", str(brief_dir))
    monkeypatch.setenv("TRADINGAGENTS_POOL_DIR", str(pool_dir))
    monkeypatch.delenv(ticker_collector.CONCURRENCY_ENV, raising=False)
    monkeypatch.delenv("TRADINGAGENTS_POOL_MAX_STALENESS_DAYS", raising=False)
    # These tests' fixtures are claude-flavored; the shipped default backend
    # is codex per D19, so pin the config env (the resolution itself is
    # covered by the dedicated default-backend test below).
    monkeypatch.setenv("TRADINGAGENTS_COLLECT_BACKEND", "claude")
    return brief_dir, pool_dir


def collector_log(brief_dir):
    return (brief_dir / "collector.log").read_text(encoding="utf-8")


def all_files(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# Fan-out over the pool (R1/R2/R3/R7, AC1)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_fanout_writes_briefs_for_core_and_opportunity(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    fake = FakeBackend(
        {"NVDA": [make_ticker_brief(ticker="NVDA")], "AVGO": [make_ticker_brief(ticker="AVGO")]}
    )
    summary = collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.as_dict() == {
        "date": DATE,
        "session": "us",
        "requested": 2,
        "written": 2,
        "skipped": 0,
        "failed": [],
    }
    for ticker in ("NVDA", "AVGO"):
        path = brief_dir / ticker / f"{DATE}.md"
        meta, _body = briefs.parse_ticker_brief(path.read_text(encoding="utf-8"))
        briefs.validate_ticker_brief_path(path, meta)  # contract-valid on disk
        assert f"{DATE} | us | {ticker} | 6 | 7.5 | written" in collector_log(brief_dir)


@pytest.mark.unit
def test_prompt_carries_seed_for_opportunity_and_no_seed_for_core(dirs):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    fake = FakeBackend(
        {"NVDA": [make_ticker_brief(ticker="NVDA")], "AVGO": [make_ticker_brief(ticker="AVGO")]}
    )
    collect_all("us", as_of=AS_OF, runner=fake)
    core_prompt = fake.prompts_for("NVDA")[0]
    opp_prompt = fake.prompts_for("AVGO")[0]
    assert NO_SEED_BLOCK in core_prompt and SEED_HEADER not in core_prompt
    assert SEED_HEADER in opp_prompt
    assert "- catalyst_type: earnings" in opp_prompt
    assert "- rationale: AI capex ramp into the Sep 4 print" in opp_prompt
    for prompt in (core_prompt, opp_prompt):
        assert f"as_of_date: {DATE}" in prompt  # {{DATE}} rendered (R2)
        assert "generator: claude-deep-search" in prompt


@pytest.mark.unit
def test_concurrency_cap_is_respected(dirs):
    _brief_dir, pool_dir = dirs
    tickers = ("ALFA", "BRVO", "CHRL", "DLTA", "ECHO", "FXTR")
    write_pool(pool_dir, core=tickers, opportunity=())
    fake = FakeBackend(
        {t: [make_ticker_brief(ticker=t)] for t in tickers}, delay=0.05
    )
    summary = collect_all("us", as_of=AS_OF, runner=fake, concurrency=2)
    assert summary.written == len(tickers)
    assert fake.max_in_flight == 2  # capped AND actually parallel


@pytest.mark.unit
def test_concurrency_env_override(dirs, monkeypatch):
    _brief_dir, pool_dir = dirs
    tickers = ("ALFA", "BRVO", "CHRL")
    write_pool(pool_dir, core=tickers, opportunity=())
    monkeypatch.setenv(ticker_collector.CONCURRENCY_ENV, "1")
    fake = FakeBackend({t: [make_ticker_brief(ticker=t)] for t in tickers}, delay=0.02)
    collect_all("us", as_of=AS_OF, runner=fake)
    assert fake.max_in_flight == 1


@pytest.mark.unit
def test_failing_ticker_is_isolated_from_the_rest(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    fake = FakeBackend(
        {"NVDA": [RuntimeError("backend crashed")], "AVGO": [make_ticker_brief(ticker="AVGO")]}
    )
    summary = collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 1
    assert summary.as_dict()["failed"] == [{"ticker": "NVDA", "reason": "backend crashed"}]
    assert (brief_dir / "AVGO" / f"{DATE}.md").exists()
    assert not (brief_dir / "NVDA").exists()
    assert f"{DATE} | us | NVDA | - | - | failed" in collector_log(brief_dir)


@pytest.mark.unit
def test_default_date_resolves_in_session_timezone(dirs, monkeypatch):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, opportunity=())
    seen = {}

    def fake_session_date(session):
        seen["session"] = session
        return AS_OF

    monkeypatch.setattr(ticker_collector, "session_date", fake_session_date)
    summary = collect_all("us", runner=FakeBackend({"NVDA": [make_ticker_brief()]}))
    assert seen["session"] == "us"
    assert summary.date == AS_OF


# ---------------------------------------------------------------------------
# Failure never leaves a partial file (R5, AC2)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_runner_crash_mid_run_leaves_no_partial_files(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    summary = collect_all(
        "us", as_of=AS_OF, runner=FakeBackend({"NVDA": [RuntimeError("killed mid-search")]})
    )
    assert summary.written == 0 and len(summary.failed) == 1
    # No temp files, no partial brief, no stray ticker directory.
    assert all_files(brief_dir) == ["collector.log"]


@pytest.mark.unit
def test_invalid_brief_never_written(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    missing_section = make_ticker_brief(titles=tuple(briefs.TICKER_SECTIONS[:-1]))
    summary = collect_all(
        "us", as_of=AS_OF, runner=FakeBackend({"NVDA": [missing_section, missing_section]})
    )
    assert [o.ticker for o in summary.failed] == ["NVDA"]
    assert "validation failed after retry" in summary.failed[0].reason
    assert all_files(brief_dir) == ["collector.log"]


# ---------------------------------------------------------------------------
# Validation + single retry with errors appended (R4, AC3)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_ticker_directory_mismatch_rejected_with_exactly_one_retry(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    wrong = make_ticker_brief(ticker="AMD")  # frontmatter ticker ≠ NVDA directory
    fake = FakeBackend(
        {"NVDA": [wrong, wrong], "AVGO": [make_ticker_brief(ticker="AVGO")]}
    )
    summary = collect_all("us", as_of=AS_OF, runner=fake)
    prompts = fake.prompts_for("NVDA")
    assert len(prompts) == 2  # exactly one retry (AC3)
    assert prompts[1].startswith(prompts[0])
    assert "does not match frontmatter ticker 'AMD'" in prompts[1]  # errors fed back
    assert [o.ticker for o in summary.failed] == ["NVDA"]
    assert summary.written == 1  # the healthy ticker still lands (AC1)
    assert not (brief_dir / "NVDA" / f"{DATE}.md").exists()


@pytest.mark.unit
def test_retry_with_valid_brief_recovers(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    bad = make_ticker_brief(n_urls=4)  # below the 5-citation floor
    fake = FakeBackend({"NVDA": [bad, make_ticker_brief()]})
    summary = collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 1
    assert summary.outcomes[0].attempts == 2
    assert (brief_dir / "NVDA" / f"{DATE}.md").read_text(encoding="utf-8") == make_ticker_brief()


@pytest.mark.unit
def test_miscounted_sources_count_is_reconciled_not_retried(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    miscounted = make_ticker_brief(n_urls=6, sources_count=5)  # model counted one short
    fake = FakeBackend({"NVDA": [miscounted]})
    summary = collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 1
    outcome = summary.outcomes[0]
    assert outcome.attempts == 1 and outcome.sources_count == 6
    written = (brief_dir / "NVDA" / f"{DATE}.md").read_text(encoding="utf-8")
    assert written == make_ticker_brief(n_urls=6)  # only the count line changed
    assert f"{DATE} | us | NVDA | 6 | 7.5 | written" in collector_log(brief_dir)


@pytest.mark.unit
def test_reconciled_sources_count_still_enforces_the_citation_floor(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    # Claims the floor but cites only 4: the body count decides, both attempts fail.
    thin = make_ticker_brief(n_urls=4, sources_count=5)
    fake = FakeBackend({"NVDA": [thin, thin]})
    summary = collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 0
    assert "only 4 distinct citation URLs" in summary.failed[0].reason
    assert not (brief_dir / "NVDA" / f"{DATE}.md").exists()


# ---------------------------------------------------------------------------
# Final Impact line (R4, AC5) — AMD 2026-12-17 was rejected twice over it
# ---------------------------------------------------------------------------

IMPACT_LINE = "**Impact**: bullish — strong dated catalyst inside two weeks."
NO_IMPACT = "The setup stays constructive into the print."
#: Punctuation, a link and a minus sign the rewrite must leave alone.
REASON = "Guide beat per [Src](https://example.com/AMD/src0); margin -2% vs 45–50% guided: *watch*."


def brief_ending(ending, *, ticker="AMD", **knobs):
    """A contract-valid brief whose final Impact line is replaced."""
    text = make_ticker_brief(ticker=ticker, **knobs)
    assert text.endswith(f"\n{IMPACT_LINE}\n")
    return text.removesuffix(f"{IMPACT_LINE}\n") + ending + "\n"


def collect_amd(pool_dir, *outputs, **kwargs):
    write_pool(pool_dir, core=(), opportunity=(("AMD", "product", "new accelerator"),))
    fake = FakeBackend({"AMD": list(outputs)})
    return collect_all("us", as_of=AS_OF, runner=fake, **kwargs), fake


@pytest.mark.unit
@pytest.mark.parametrize(("line", "direction"), [
    (f"**Impact:** mixed — {REASON}", "mixed"),
    (f"Impact: mixed — {REASON}", "mixed"),
    (f"**Impact**：bullish — {REASON}", "bullish"),
    (f"**Impact：** bearish — {REASON}", "bearish"),
    (f"Impact：Neutral — {REASON}", "neutral"),
    (f"**Impact**: **bullish** — {REASON}", "bullish"),
    (f"**Impact:** **Mixed** – {REASON}", "mixed"),
    (f"**Impact**: BEARISH - {REASON}", "bearish"),
    (f"  **Impact:** Bullish—{REASON}  ", "bullish"),
])
def test_a_formatting_variant_of_the_final_impact_is_written_canonically(dirs, line, direction):
    brief_dir, pool_dir = dirs
    raw = brief_ending(line, sources_count=5)  # miscounted too: both rewrites apply
    with pytest.raises(ContractError, match="must end with a final"):
        briefs.parse_ticker_brief(raw)  # the shared validator stays strict
    summary, fake = collect_amd(pool_dir, raw)
    assert (summary.written, summary.outcomes[0].attempts, len(fake.calls)) == (1, 1, 1)
    written = (brief_dir / "AMD" / f"{DATE}.md").read_text(encoding="utf-8")
    trailing = "  " if line.endswith("  ") else ""
    assert written == brief_ending(f"**Impact**: {direction} — {REASON}{trailing}")
    briefs.parse_ticker_brief(written)


@pytest.mark.unit
@pytest.mark.parametrize("ending", [
    IMPACT_LINE,
    f"{IMPACT_LINE}\n\n  ",
    "**Impact**:bullish—tight spacing.",
    "**Impact**: mixed - a hyphen the validator accepts.",
    f"**Impact**: bearish — {REASON}",
    "**Impact**:mixed–tight en dash.",
    "**Impact**: bullish -- a double dash.",
    "**Impact**: bullish — -2% margin is priced in - a post-print re-rating follows.",
    "**Impact**: bullish — the read is mixed: guide up, margin down; net impact: positive.",
    "**Impact**: bullish — the read is mixed: better deliveries, softer margins.",
    "**Impact**: bullish — mixed margins are priced in; bearish positioning helps.",
    f"**Impact**: mixed — {REASON}\n\n**Impact**: mixed — {REASON}",  # MU 2026-11-30: one read, repeated
    f"The impact: mixed margins.\n2. Net impact: positive.\n\n{IMPACT_LINE}",  # prose, not labels
])
def test_a_line_the_validator_accepts_is_never_touched(dirs, ending):
    brief_dir, pool_dir = dirs
    text = brief_ending(ending)
    assert ticker_collector.normalize_final_impact(text) == text
    summary, fake = collect_amd(pool_dir, text)
    assert (summary.written, len(fake.calls)) == (1, 1)
    assert (brief_dir / "AMD" / f"{DATE}.md").read_text(encoding="utf-8") == text


@pytest.mark.unit
@pytest.mark.parametrize("ending", [
    NO_IMPACT,
    "Impact: — a reason without a direction.",
    "Impact: positive — not a contract direction.",
    "Impact: slightly bullish — qualified.",
    "Impact: bullish-leaning on the guide.",
    "Impact: bullish (near term) — qualified.",
    "**Impact:** bullish|bearish|neutral|mixed — a copied choice.",
    "Impact: bullish/bearish — two directions.",
    "Impact: bullish to mixed — two directions.",
    "Impact: bullish — bearish — two directions.",
    "Impact: bullish — near term; bearish — long term.",
    "Impact: bullish — up. Impact: bearish — down.",
    "Impact: bullish",
    "Impact: bullish —",
    "Impact: bullish — ...",
    "Impact: bullish — <one-line rationale>",
    "Impact: bullish — one-line rationale",
    "Impact: bullish — TBD",
    "**Impact: bullish — the whole line in bold.**",
    "Net impact: bullish — another label.",
    "Impact: bullish — a reason.\nImpact: bearish — another.",
    "Impact: bullish — a reason.\n\nSources: Reuters, WSJ.",
    "Impact: bullish — a reason.\n```",
    f"{IMPACT_LINE}\n\nNote: generated from public sources.",
])
def test_an_unclear_final_impact_is_left_for_the_validator_to_reject(ending):
    text = brief_ending(ending)
    assert ticker_collector.normalize_final_impact(text) == text
    with pytest.raises(ContractError) as exc:
        briefs.parse_ticker_brief(text)
    assert any("must end with a final" in error for error in exc.value.errors)


@pytest.mark.unit
def test_a_variant_is_not_rewritten_when_the_brief_has_another_impact_line():
    text = brief_ending(f"Impact: bullish — {REASON}").replace(
        "## Risks\n\n", "## Risks\n\n**Impact**: bearish — a section read.\n\n")
    assert ticker_collector.normalize_final_impact(text) == text
    with pytest.raises(ContractError):
        briefs.parse_ticker_brief(text)


@pytest.mark.unit
@pytest.mark.parametrize("label", [
    "1. **Impact**:", "2) Impact:", "+ Impact:", "• Impact:", "  > 3. • __Impact__:",
])
def test_a_list_marker_does_not_hide_an_earlier_impact_line(dirs, label):
    brief_dir, pool_dir = dirs
    text = brief_ending(f"{label} mixed — {REASON}\n\nImpact: bullish — guide raised.")
    assert ticker_collector.normalize_final_impact(text) == text
    summary, fake = collect_amd(pool_dir, text, text)
    assert (summary.written, len(fake.calls)) == (0, 2)
    assert MULTIPLE_ERROR in summary.failed[0].reason
    assert all_files(brief_dir) == ["collector.log"]


@pytest.mark.unit
@pytest.mark.parametrize("retry", [IMPACT_LINE, "**Impact:** Bullish — strong dated catalyst inside two weeks."])
@pytest.mark.parametrize("first", [NO_IMPACT, "**Impact**: bullish|bearish — undecided."])
def test_a_bad_final_impact_gets_one_retry_with_the_exact_line(dirs, first, retry):
    brief_dir, pool_dir = dirs
    summary, fake = collect_amd(pool_dir, brief_ending(first), brief_ending(retry))
    assert (summary.written, summary.outcomes[0].attempts) == (1, 2)
    prompt, retry_prompt = fake.prompts_for("AMD")
    assert retry_prompt.startswith(prompt)
    assert "- brief must end with a final" in retry_prompt  # the validator's error, fed back
    assert retry_prompt.endswith(ticker_collector.RETRY_FINAL_LINE)  # the last thing it reads
    assert (brief_dir / "AMD" / f"{DATE}.md").read_text(encoding="utf-8") == brief_ending(IMPACT_LINE)


@pytest.mark.unit
def test_two_bad_final_impacts_fail_visibly_and_write_nothing(dirs):
    brief_dir, pool_dir = dirs
    bad = brief_ending(NO_IMPACT)
    summary, fake = collect_amd(pool_dir, bad, bad)
    assert len(fake.calls) == 2  # never a third
    (failed,) = summary.failed
    assert failed.ticker == "AMD"
    assert failed.reason.startswith("validation failed after retry")
    assert "must end with a final" in failed.reason
    assert all_files(brief_dir) == ["collector.log"]
    assert f"{DATE} | us | AMD | - | - | failed" in collector_log(brief_dir)


NO_REASON_ERROR = "the final Impact line has no real reason"
MULTIPLE_ERROR = "brief has multiple different Impact lines"
COMPOUND_ERROR = "the final Impact line joins its direction to another word"
SECOND_VERDICT_ERROR = "the final Impact line gives a second verdict"


@pytest.mark.unit
@pytest.mark.parametrize("ending", [
    "Impact: bullish-mixed — guide up, margin down.",
    "**Impact:** Bullish-bearish — undecided.",
    "**Impact**: **bullish**-leaning on the guide.",
    "Impact: bullish — mixed — guide up, margin down.",
    "**Impact:** bullish — good. Impact: mixed — downside.",
    "Impact: bullish — guide - mixed - margin.",  # rewritten first, then rejected
])
def test_a_variant_with_a_compound_or_second_direction_is_never_written(dirs, ending):
    brief_dir, pool_dir = dirs
    summary, fake = collect_amd(pool_dir, brief_ending(ending), brief_ending(ending))
    assert (summary.written, len(summary.failed), len(fake.calls)) == (0, 1, 2)
    assert all_files(brief_dir) == ["collector.log"]


@pytest.mark.unit
@pytest.mark.parametrize(("ending", "error"), [
    ("**Impact**: bullish-mixed — guide up, margin down.", COMPOUND_ERROR),
    ("**Impact**: bullish-bearish — undecided.", COMPOUND_ERROR),
    ("**Impact**: bullish-leaning on the guide.", COMPOUND_ERROR),
    ("**Impact**: bullish- a hyphen spaced on one side.", COMPOUND_ERROR),
    ("**Impact**: bullish -a hyphen spaced on one side.", COMPOUND_ERROR),
    ("**Impact**: bullish — mixed — guide up, margin down.", SECOND_VERDICT_ERROR),
    ("**Impact**:bullish—mixed—guide up, margin down.", SECOND_VERDICT_ERROR),
    ("**Impact**: bullish - **Mixed** - guide up, margin down.", SECOND_VERDICT_ERROR),
    ("**Impact**: bullish — mixed-bearish — guide up, margin down.", SECOND_VERDICT_ERROR),
    ("**Impact**: bullish — mixed.", SECOND_VERDICT_ERROR),
    ("**Impact**: bullish — good. Impact: mixed — downside.", SECOND_VERDICT_ERROR),
    ("**Impact**: bullish — good. **Impact**: mixed on the downside.", SECOND_VERDICT_ERROR),
    ("**Impact**: bullish — guide; bearish — caution.", SECOND_VERDICT_ERROR),
    ("**Impact**: bullish — <one-line rationale>", NO_REASON_ERROR),
    ("**Impact**: bullish -- <one-line rationale>", NO_REASON_ERROR),
    ("**Impact**: mixed — TBD", NO_REASON_ERROR),
    ("**Impact**: bullish — ...", NO_REASON_ERROR),
    (f"**Impact**: mixed — {REASON}\n\n{IMPACT_LINE}", MULTIPLE_ERROR),
    (f"**Impact:** **Mixed** — {REASON}\n\n{IMPACT_LINE}", MULTIPLE_ERROR),
    (f"- Impact: mixed — {REASON}\n\n{IMPACT_LINE}", MULTIPLE_ERROR),
    (f"1. **Impact**: mixed — {REASON}\n\n{IMPACT_LINE}", MULTIPLE_ERROR),
    (f"+ Impact: mixed — {REASON}\n\n{IMPACT_LINE}", MULTIPLE_ERROR),
    (f"• Impact: mixed — {REASON}\n\n{IMPACT_LINE}", MULTIPLE_ERROR),
])
def test_a_canonical_last_line_does_not_hide_a_missing_or_conflicting_read(dirs, caplog, ending, error):
    brief_dir, pool_dir = dirs
    bad = brief_ending(ending)
    briefs.parse_ticker_brief(bad)  # the shared validator accepts it
    with caplog.at_level("INFO"):
        summary, fake = collect_amd(pool_dir, bad, bad)
    assert (summary.written, len(fake.calls)) == (0, 2)
    (failed,) = summary.failed
    assert failed.reason.startswith("validation failed after retry") and error in failed.reason
    for logged in (failed.reason, caplog.text, collector_log(brief_dir)):
        assert REASON not in logged and "<one-line" not in logged
    assert all_files(brief_dir) == ["collector.log"]

    summary, fake = collect_amd(pool_dir, bad, brief_ending(IMPACT_LINE))
    assert (summary.written, summary.outcomes[0].attempts) == (1, 2)
    assert f"- {error}" in fake.prompts_for("AMD")[1]
    assert (brief_dir / "AMD" / f"{DATE}.md").read_text(encoding="utf-8") == brief_ending(IMPACT_LINE)


@pytest.mark.unit
def test_a_failed_forced_recollection_keeps_the_existing_brief(dirs):
    brief_dir, pool_dir = dirs
    existing = brief_ending(IMPACT_LINE)
    collect_amd(pool_dir, existing)
    summary, _fake = collect_amd(pool_dir, brief_ending(NO_IMPACT), brief_ending("Impact: bullish"), force=True)
    assert len(summary.failed) == 1
    assert (brief_dir / "AMD" / f"{DATE}.md").read_text(encoding="utf-8") == existing
    assert all_files(brief_dir) == [f"AMD/{DATE}.md", "collector.log"]  # nothing archived


@pytest.mark.unit
def test_a_mixed_variant_still_blocks_the_buy_downstream(dirs):
    """The adapter (S8c) and the digest match the contract's exact form: a
    ``mixed`` left as a variant would read as no Impact and let the BUY go."""
    from pipeline.execution_adapter import brief_impact_reason
    from pipeline.research_digest import _last_impact

    brief_dir, pool_dir = dirs
    raw = brief_ending(f"**Impact:** **Mixed** — {REASON}")
    assert _last_impact(raw) is None
    summary, _fake = collect_amd(pool_dir, raw)
    assert summary.written == 1
    path = brief_dir / "AMD" / f"{DATE}.md"
    ref = SimpleNamespace(path=f"AMD/{DATE}.md", sha256=sha256_file(path))
    record = SimpleNamespace(run_id="r1", inputs=SimpleNamespace(ticker_brief=ref))
    assert brief_impact_reason(record, SimpleNamespace(ticker_brief_dir=brief_dir)) == "mixed-brief"


@pytest.mark.unit
def test_the_prompt_shows_the_four_exact_openings_and_no_choice_to_copy():
    prompt = render_ticker_prompt(AS_OF, "AMD", "us", "claude-deep-search", NO_SEED_BLOCK)
    for text in (prompt, ticker_collector.RETRY_FINAL_LINE):
        for direction in ("bullish", "bearish", "neutral", "mixed"):
            opening = f"**Impact**: {direction} —"
            assert text.count(f"- `{opening}`\n") == 1
            assert briefs._IMPACT_RE.match(opening) is None  # copied without a reason: rejected
            assert briefs._IMPACT_RE.match(f"{opening} a reason")
        assert "bullish|bearish" not in text and "rationale>" not in text
    assert "nothing\n  after it" in prompt
    last = prompt.rstrip().splitlines()[-1]
    assert "your one Impact line" in last and briefs._IMPACT_RE.match(last) is None


# ---------------------------------------------------------------------------
# Idempotence and --force (R5, AC4)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_existing_brief_skips_without_invoking_backend(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    collect_all("us", as_of=AS_OF, runner=FakeBackend({"NVDA": [make_ticker_brief()]}))

    second = FakeBackend({"NVDA": []})
    summary = collect_all("us", as_of=AS_OF, runner=second)
    assert second.calls == []  # backend never invoked (R5)
    assert summary.as_dict()["skipped"] == 1 and summary.written == 0
    assert summary.success  # all-skipped is success (R6)
    assert f"{DATE} | us | NVDA | - | - | skipped" in collector_log(brief_dir)


@pytest.mark.unit
def test_force_overwrites_and_archives_previous_revision(dirs, collector_clock):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    # The archive is named by the displaced revision's collector stamp; the
    # model's own time (09:00) never reaches disk.
    first = make_ticker_brief(generated_at="2026-08-08T11:00:00Z")
    second = make_ticker_brief(generated_at="2026-08-08T12:40:00Z")
    model_time = make_ticker_brief(generated_at="2026-08-08T09:00:00Z")
    collector_clock.queue.append(datetime(2026, 8, 8, 11, 0, tzinfo=timezone.utc))
    collect_all("us", as_of=AS_OF, runner=FakeBackend({"NVDA": [model_time]}))

    summary = collect_all("us", as_of=AS_OF, force=True, runner=FakeBackend({"NVDA": [model_time]}))
    assert summary.written == 1
    target = brief_dir / "NVDA" / f"{DATE}.md"
    assert target.read_text(encoding="utf-8") == second
    archived = brief_dir / "NVDA" / "archive" / f"{DATE}.2026-08-08T11:00:00Z.md"
    assert archived.read_text(encoding="utf-8") == first  # revision preserved


# ---------------------------------------------------------------------------
# Pool reading rule + core-yaml fallback (R1)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_stale_pool_within_cap_warns_and_still_collects(dirs, caplog):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, date_str="2026-08-06")  # gap 2 ≤ default cap 3
    fake = FakeBackend(
        {"NVDA": [make_ticker_brief(ticker="NVDA")], "AVGO": [make_ticker_brief(ticker="AVGO")]}
    )
    with caplog.at_level("WARNING", logger="pipeline.ticker_collector"):
        summary = collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 2  # core AND opportunity still collected
    assert "STALE POOL" in caplog.text


@pytest.mark.unit
def test_pool_beyond_staleness_cap_falls_back_to_core_yaml(dirs):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, date_str="2026-08-01")  # gap 7 > cap 3 ⇒ absent
    pool_dir.mkdir(parents=True, exist_ok=True)
    (pool_dir / "core.us.yaml").write_text(
        "- ticker: NVDA\n  note: holding\n", encoding="utf-8"
    )
    fake = FakeBackend({"NVDA": [make_ticker_brief(ticker="NVDA")]})
    summary = collect_all("us", as_of=AS_OF, runner=fake)
    # Opportunity layer dropped; core coverage survives via the yaml (R1).
    assert {t for _b, t, _p in fake.calls} == {"NVDA"}
    assert summary.as_dict()["requested"] == 1 and summary.written == 1


@pytest.mark.unit
def test_missing_pool_falls_back_to_core_yaml(dirs):
    brief_dir, pool_dir = dirs
    pool_dir.mkdir(parents=True, exist_ok=True)
    (pool_dir / "core.us.yaml").write_text("- ticker: NVDA\n", encoding="utf-8")
    summary = collect_all("us", as_of=AS_OF, runner=FakeBackend({"NVDA": [make_ticker_brief()]}))
    assert summary.written == 1
    assert (brief_dir / "NVDA" / f"{DATE}.md").exists()


@pytest.mark.unit
def test_core_yaml_skips_other_session_symbols(dirs, caplog):
    _brief_dir, pool_dir = dirs
    pool_dir.mkdir(parents=True, exist_ok=True)
    (pool_dir / "core.us.yaml").write_text(
        "- ticker: NVDA\n- ticker: 0700.HK\n", encoding="utf-8"
    )
    fake = FakeBackend({"NVDA": [make_ticker_brief()]})
    with caplog.at_level("WARNING", logger="pipeline.ticker_collector"):
        summary = collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.as_dict()["requested"] == 1  # only the us symbol
    assert "0700.HK" in caplog.text


@pytest.mark.unit
def test_cn_session_collects_cn_symbols(dirs):
    brief_dir, pool_dir = dirs
    pool_dir.mkdir(parents=True, exist_ok=True)
    (pool_dir / "core.cn.yaml").write_text("- ticker: 0700.HK\n", encoding="utf-8")
    fake = FakeBackend({"0700.HK": [make_ticker_brief(ticker="0700.HK", session="cn")]})
    summary = collect_all("cn", as_of=AS_OF, runner=fake)
    assert summary.written == 1
    path = brief_dir / "0700.HK" / f"{DATE}.md"
    meta, _ = briefs.parse_ticker_brief(path.read_text(encoding="utf-8"))
    assert meta.session == "cn"


@pytest.mark.unit
def test_no_pool_and_no_core_raises_distinct_no_tickers_error(dirs):
    with pytest.raises(NoTickersError, match="no tickers to collect"):
        collect_all("us", as_of=AS_OF, runner=FakeBackend({}))


@pytest.mark.unit
def test_unreadable_pool_is_a_collector_error(dirs):
    _brief_dir, pool_dir = dirs
    path = pool_dir / "us" / f"{DATE}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(CollectorError, match="pool file unreadable"):
        collect_all("us", as_of=AS_OF, runner=FakeBackend({}))


# ---------------------------------------------------------------------------
# --tickers subset (R1, AC4)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_tickers_subset_collects_only_that_subset(dirs):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    fake = FakeBackend({"AVGO": [make_ticker_brief(ticker="AVGO")]})
    summary = collect_all("us", as_of=AS_OF, tickers=["AVGO"], runner=fake)
    assert {t for _b, t, _p in fake.calls} == {"AVGO"}
    assert summary.as_dict()["requested"] == 1 and summary.written == 1
    assert not (brief_dir / "NVDA").exists()


@pytest.mark.unit
def test_tickers_subset_unknown_ticker_fails_that_ticker(dirs):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    fake = FakeBackend({"NVDA": [make_ticker_brief()]})
    summary = collect_all("us", as_of=AS_OF, tickers=["NVDA", "TSLA"], runner=fake)
    assert summary.written == 1
    assert summary.as_dict()["failed"] == [
        {"ticker": "TSLA", "reason": "not in pool (core ∪ opportunity) for this session"}
    ]


# ---------------------------------------------------------------------------
# Prompt template (R2)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_prompt_contains_contract_scale_verbatim_and_anti_inflation():
    prompt = render_ticker_prompt(AS_OF, "NVDA", "us", "claude-deep-search", NO_SEED_BLOCK)
    assert "0–3 nothing actionable" in prompt
    assert "4–6 notable but not imminent" in prompt
    assert "7–8 strong dated catalyst inside ~2 weeks" in prompt
    assert "9–10 imminent, high-impact (≤ 48h)" in prompt
    assert "Do NOT inflate the score" in prompt
    assert "`earnings|product|regulatory|M&A|guidance|flow|macro-exposure|other`" in prompt
    assert "catalyst_window" in prompt
    for section in briefs.TICKER_SECTIONS:
        assert f"## {section}" in prompt
    assert "ticker: NVDA" in prompt and f"as_of_date: {DATE}" in prompt


@pytest.mark.unit
def test_prompt_carries_the_macro_prompts_source_conflict_rule():
    from tests.test_macro_collector import SOURCE_CONFLICT_CLAUSES

    for session in ("us", "cn"):
        prompt = " ".join(render_ticker_prompt(AS_OF, "NVDA", session, "claude-deep-search", NO_SEED_BLOCK).split())
        for clause in SOURCE_CONFLICT_CLAUSES:
            assert clause in prompt, (session, clause)


@pytest.mark.unit
def test_prompt_render_raises_on_unresolved_placeholder(tmp_path):
    template = tmp_path / "broken.md"
    template.write_text("hello {{TICKER}} {{BOGUS}}", encoding="utf-8")
    with pytest.raises(TemplateError, match="BOGUS"):
        render_ticker_prompt(
            AS_OF, "NVDA", "us", "claude-deep-search", "seed", template_path=template
        )


# ---------------------------------------------------------------------------
# Default backend runner (subprocess boundary, faked)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_default_runner_claude_command(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["input"] = kwargs.get("input")
        seen["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(
            cmd, 0, stdout=claude_envelope("BRIEF TEXT"), stderr=""
        )

    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)
    assert ticker_collector.default_runner("claude", "PROMPT") == "BRIEF TEXT"
    # D20: hermetic web-only session, pinned collect model/effort, JSON
    # envelope — never the CLI's interactive defaults.
    assert seen["cmd"] == [
        "claude", "-p",
        "--safe-mode",
        "--tools", "WebSearch,WebFetch",
        "--allowedTools", "WebSearch,WebFetch",
        "--strict-mcp-config",
        "--permission-mode", "dontAsk",
        "--no-session-persistence",
        "--model", "claude-sonnet-5-5", "--effort", "medium",
        "--output-format", "stream-json", "--verbose",
    ]
    assert seen["input"] == "PROMPT"  # prompt goes over stdin
    assert seen["timeout"] == ticker_collector.BACKEND_TIMEOUT_SECONDS  # ceiling default


@pytest.mark.unit
def test_default_runner_codex_command_is_a_working_invocation(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(cmd, 0, stdout="BRIEF TEXT", stderr="")

    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)
    assert ticker_collector.default_runner("codex", "PROMPT") == "BRIEF TEXT"
    # codex (selectable collection backend since D20): web search on, git-repo
    # trust check skipped (components inherit an arbitrary cwd), prompt over
    # stdin, plain-text stdout passed through.
    assert seen["cmd"] == ["codex", "exec", "-c", "tools.web_search=true", "--skip-git-repo-check", "-"]
    assert seen["input"] == "PROMPT"


@pytest.mark.unit
def test_default_backend_is_claude_when_env_unset(dirs, monkeypatch):
    # D20: with no TRADINGAGENTS_COLLECT_BACKEND set, the fan-out collects on
    # claude and stamps claude-deep-search briefs.
    _brief_dir, pool_dir = dirs
    monkeypatch.delenv("TRADINGAGENTS_COLLECT_BACKEND", raising=False)
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    fake = FakeBackend({"NVDA": [make_ticker_brief(generator="claude-deep-search")]})
    summary = collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 1
    backend, _ticker, prompt = fake.calls[0]
    assert backend == "claude"
    assert "generator: claude-deep-search" in prompt


@pytest.mark.unit
def test_default_runner_records_ticker_usage(tmp_path, monkeypatch):
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("TRADINGAGENTS_CLAUDE_USAGE_LOG", str(log))

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=claude_envelope("BRIEF"), stderr="")

    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)
    assert ticker_collector.default_runner("claude", "PROMPT") == "BRIEF"
    record = json.loads(log.read_text())
    assert (record["component"], record["model"], record["effort"]) == (
        "ticker_collector",
        "claude-sonnet-5-5",
        "medium",
    )


@pytest.mark.unit
def test_default_runner_rejects_an_errored_claude_envelope(tmp_path, monkeypatch):
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("TRADINGAGENTS_CLAUDE_USAGE_LOG", str(log))

    def fake_run(cmd, **kwargs):
        envelope = claude_envelope("usage limit reached", is_error=True)
        return subprocess.CompletedProcess(cmd, 0, stdout=envelope, stderr="")

    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)
    with pytest.raises(CollectorError, match="error result: usage limit reached"):
        ticker_collector.default_runner("claude", "PROMPT")
    # Review F1: the errored call's spend is still logged, marked as an error.
    record = json.loads(log.read_text())
    assert (record["component"], record["outcome"]) == ("ticker_collector", "error")
    assert record["total_cost_usd"] == 0.12


@pytest.mark.unit
def test_default_runner_logs_usage_of_a_nonzero_exit_envelope(tmp_path, monkeypatch):
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("TRADINGAGENTS_CLAUDE_USAGE_LOG", str(log))

    def fake_run(cmd, **kwargs):
        envelope = claude_envelope("max turns", subtype="error_max_turns", is_error=True)
        return subprocess.CompletedProcess(cmd, 1, stdout=envelope, stderr="max turns")

    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)
    with pytest.raises(CollectorError, match="exited 1: max turns"):
        ticker_collector.default_runner("claude", "PROMPT")
    record = json.loads(log.read_text())
    assert (record["outcome"], record["output_tokens"]) == ("error", 40)


@pytest.mark.unit
def test_codex_failures_never_touch_the_claude_usage_log(tmp_path, monkeypatch):
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("TRADINGAGENTS_CLAUDE_USAGE_LOG", str(log))

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout=claude_envelope("x"), stderr="boom")

    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)
    with pytest.raises(CollectorError):
        ticker_collector.default_runner("codex", "PROMPT")
    assert not log.exists()


@pytest.mark.unit
def test_explicit_backend_beats_the_env_default(dirs):
    # dirs pins TRADINGAGENTS_COLLECT_BACKEND=claude; the explicit argument
    # still wins (CLI --backend routes through the same parameter).
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    fake = FakeBackend({"NVDA": [make_ticker_brief(generator="codex-deep-search")]})
    summary = collect_all("us", as_of=AS_OF, backend="codex", runner=fake)
    assert summary.written == 1
    assert fake.calls[0][0] == "codex"


@pytest.mark.unit
def test_fanout_backend_timeout_fits_the_component_budget():
    f = ticker_collector.fanout_backend_timeout
    assert f(2, 3, 2700.0) == 1800.0  # ceiling
    assert f(15, 3, 2700.0) == 516.0  # 2580 / 5 waves
    assert f(4, 1, 2700.0) == 645.0   # 2580 / 4 waves


@pytest.mark.unit
def test_fanout_passes_job_window_and_deadline_to_default_runner(dirs, monkeypatch):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    monkeypatch.delenv("TRADINGAGENTS_TIMEOUT_TICKER_COLLECTORS", raising=False)
    seen = {}

    def fake_default_runner(backend, prompt, timeout=None, deadline=None):
        seen["timeout"] = timeout
        seen["deadline"] = deadline
        return make_ticker_brief()

    monkeypatch.setattr(ticker_collector, "default_runner", fake_default_runner)
    clock = iter((100.0, 100.0))  # aggregate start, then the worker begins
    monkeypatch.setattr(ticker_collector.time, "monotonic", lambda: next(clock))
    summary = collect_all("us", as_of=AS_OF)  # no injected runner: default path
    assert summary.written == 1
    assert seen == {"timeout": 1800.0, "deadline": 1900.0}


@pytest.mark.unit
def test_ticker_retry_uses_the_remaining_job_deadline(dirs, monkeypatch):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    timeouts = []
    clock = iter((100.0, 100.0, 100.0, 400.0))

    def fake_run(cmd, **kwargs):
        timeouts.append(kwargs["timeout"])
        text = (
            make_ticker_brief(titles=tuple(briefs.TICKER_SECTIONS[:-1]))
            if len(timeouts) == 1
            else make_ticker_brief()
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=claude_envelope(text), stderr="")

    monkeypatch.setattr(ticker_collector.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)
    summary = collect_all("us", as_of=AS_OF)

    assert summary.written == 1
    assert timeouts == [1800.0, 1500.0]


@pytest.mark.unit
def test_queued_ticker_cannot_start_after_the_aggregate_deadline(dirs, monkeypatch):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA", "AVGO"), opportunity=())
    launched = []
    # Aggregate deadline: 100 + (121 - 120) = 101. NVDA starts at 100;
    # constrained concurrency queues AVGO until monotonic time 102.
    clock = iter((100.0, 100.0, 100.0, 102.0, 102.0))

    def fake_run(cmd, **kwargs):
        prompt = kwargs["input"]
        ticker = re.search(r"^ticker: (\S+)$", prompt, re.MULTILINE).group(1)
        launched.append((ticker, kwargs["timeout"]))
        return subprocess.CompletedProcess(
            cmd, 0, stdout=claude_envelope(make_ticker_brief(ticker=ticker)), stderr=""
        )

    monkeypatch.setenv("TRADINGAGENTS_TIMEOUT_TICKER_COLLECTORS", "121")
    monkeypatch.setattr(ticker_collector.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)

    summary = collect_all("us", as_of=AS_OF, concurrency=1)

    assert summary.written == 1
    assert [(outcome.ticker, outcome.outcome) for outcome in summary.outcomes] == [
        ("NVDA", "written"),
        ("AVGO", "failed"),
    ]
    assert launched == [("NVDA", 1.0)]


@pytest.mark.unit
def test_default_runner_nonzero_exit_raises_one_line_reason(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="not logged in\nmore detail")

    monkeypatch.setattr(ticker_collector.subprocess, "run", fake_run)
    with pytest.raises(CollectorError, match="exited 2: not logged in"):
        ticker_collector.default_runner("codex", "PROMPT")


# ---------------------------------------------------------------------------
# CLI (JSON summary + exit codes, R6)
# ---------------------------------------------------------------------------


def last_stdout_json(capsys):
    captured = capsys.readouterr()
    return json.loads(captured.out.strip().splitlines()[-1]), captured.err


@pytest.mark.unit
def test_cli_partial_success_exits_zero_with_json_summary(dirs, capsys):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    fake = FakeBackend(
        {"NVDA": [RuntimeError("boom")], "AVGO": [make_ticker_brief(ticker="AVGO")]}
    )
    rc = main(["--session", "us", "--date", DATE], runner=fake)
    summary, _err = last_stdout_json(capsys)
    assert rc == 0  # partial success is success (R6)
    assert summary == {
        "date": DATE,
        "session": "us",
        "requested": 2,
        "written": 1,
        "skipped": 0,
        "failed": [{"ticker": "NVDA", "reason": "boom"}],
    }


@pytest.mark.unit
def test_cli_all_skipped_exits_zero(dirs, capsys):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    assert main(["--session", "us", "--date", DATE],
                runner=FakeBackend({"NVDA": [make_ticker_brief()]})) == 0
    capsys.readouterr()
    rc = main(["--session", "us", "--date", DATE], runner=FakeBackend({"NVDA": []}))
    summary, _err = last_stdout_json(capsys)
    assert rc == 0
    assert summary["skipped"] == 1 and summary["written"] == 0 and summary["failed"] == []


@pytest.mark.unit
def test_cli_every_ticker_failed_exits_nonzero(dirs, capsys):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    rc = main(
        ["--session", "us", "--date", DATE],
        runner=FakeBackend({"NVDA": [RuntimeError("boom")]}),
    )
    summary, err = last_stdout_json(capsys)
    assert rc == 1
    assert summary["failed"] == [{"ticker": "NVDA", "reason": "boom"}]
    assert "all 1 requested ticker(s) failed" in err


@pytest.mark.unit
def test_cli_rerun_with_skipped_and_failed_mix_exits_zero(dirs, capsys):
    # R6: non-zero only when EVERY ticker failed. On a rerun the healthy
    # ticker skips (its brief already exists — R5) and the broken one fails
    # again: the day's on-disk coverage is identical to the exit-0 first run,
    # so the rerun must be exit 0 too, not a whole-component failure.
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    assert (
        main(
            ["--session", "us", "--date", DATE],
            runner=FakeBackend(
                {"NVDA": [make_ticker_brief()], "AVGO": [RuntimeError("boom")]}
            ),
        )
        == 0
    )
    capsys.readouterr()

    rc = main(
        ["--session", "us", "--date", DATE],
        runner=FakeBackend({"AVGO": [RuntimeError("boom")]}),
    )
    summary, err = last_stdout_json(capsys)
    assert rc == 0
    assert summary["written"] == 0 and summary["skipped"] == 1
    assert summary["failed"] == [{"ticker": "AVGO", "reason": "boom"}]
    assert "requested ticker(s) failed" not in err  # no all-failed banner


@pytest.mark.unit
def test_cli_no_tickers_is_a_distinct_exit(dirs, capsys):
    rc = main(["--session", "us", "--date", DATE], runner=FakeBackend({}))
    assert rc == 3  # distinct from ordinary failure (R1)
    err = capsys.readouterr().err
    assert "no tickers to collect" in err


@pytest.mark.unit
def test_cli_unreadable_pool_exits_one(dirs, capsys):
    _brief_dir, pool_dir = dirs
    path = pool_dir / "us" / f"{DATE}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    rc = main(["--session", "us", "--date", DATE], runner=FakeBackend({}))
    assert rc == 1
    assert "pool file unreadable" in capsys.readouterr().err


@pytest.mark.unit
def test_cli_tickers_and_force_flags(dirs, capsys, collector_clock):
    brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    collector_clock.queue.append(datetime(2026, 8, 8, 11, 0, tzinfo=timezone.utc))
    first = make_ticker_brief(ticker="AVGO", generated_at="2026-08-08T11:00:00Z")
    assert main(
        ["--session", "us", "--date", DATE, "--tickers", "AVGO"],
        runner=FakeBackend({"AVGO": [first]}),
    ) == 0
    capsys.readouterr()

    second = make_ticker_brief(ticker="AVGO", generated_at="2026-08-08T12:40:00Z")
    forced = FakeBackend({"AVGO": [second]})
    rc = main(
        ["--session", "us", "--date", DATE, "--tickers", "AVGO", "--force"], runner=forced
    )
    summary, _err = last_stdout_json(capsys)
    assert rc == 0 and summary["written"] == 1
    assert len(forced.calls) == 1
    assert (brief_dir / "AVGO" / f"{DATE}.md").read_text(encoding="utf-8") == second
    archive = brief_dir / "AVGO" / "archive" / f"{DATE}.2026-08-08T11:00:00Z.md"
    assert archive.read_text(encoding="utf-8") == first
    assert not (brief_dir / "NVDA").exists()  # subset respected across both runs


@pytest.mark.unit
def test_cli_backend_flag_selects_generator(dirs):
    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    fake = FakeBackend({"NVDA": [make_ticker_brief(generator="codex-deep-search")]})
    assert main(["--session", "us", "--date", DATE, "--backend", "codex"], runner=fake) == 0
    backend, _ticker, prompt = fake.calls[0]
    assert backend == "codex"
    assert "generator: codex-deep-search" in prompt


@pytest.mark.unit
@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--session", "eu"],
        ["--session", "us", "--date", "08/08/2026"],
        ["--session", "us", "--backend", "gemini"],
    ],
)
def test_cli_rejects_invalid_arguments(argv, capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    assert excinfo.value.code == 2


@pytest.mark.unit
def test_module_invocable_via_python_dash_m():
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-m", "pipeline.ticker_collector", "--help"],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=repo_root,
    )
    assert proc.returncode == 0
    assert "--session" in proc.stdout
    assert "--tickers" in proc.stdout
    assert "--backend" in proc.stdout


# ---------------------------------------------------------------------------
# Decision-funnel events (specs/decision-funnel.md R1)
# ---------------------------------------------------------------------------


def _add_watch(pool_path, ticker="WDC", score=7.0):
    payload = json.loads(pool_path.read_text(encoding="utf-8"))
    payload["watch"] = [
        {
            "ticker": ticker,
            "score": score,
            "catalyst_type": "earnings",
            "rationale": "watching",
            "citations": ["https://example.com/w"],
            "technical": {"gate": "watch"},
        }
    ]
    pool_path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.unit
def test_collect_records_outcomes_and_uncollected_watch(dirs, tmp_path):
    from pipeline.funnel_events import FunnelEvents

    _brief_dir, pool_dir = dirs
    _add_watch(write_pool(pool_dir))
    fake = FakeBackend(
        {"NVDA": [RuntimeError("backend crashed")], "AVGO": [make_ticker_brief(ticker="AVGO")]}
    )
    events = FunnelEvents(tmp_path / "state", "us", AS_OF, "ticker_collectors")
    collect_all("us", as_of=AS_OF, runner=fake, funnel=events)
    codes = {e["ticker"]: (e["outcome"], e["code"], e["reason"]) for e in events.emitted}
    assert codes == {
        # Core is analysed without its brief: a failed collection is info.
        "NVDA": ("info", "failed", "backend crashed"),
        "AVGO": ("passed", "written", ""),
        "WDC": ("excluded", "not-collected-watch", "watch layer is not collected"),
    }
    # A second run finds the brief on disk.
    again = FunnelEvents(tmp_path / "state", "us", AS_OF, "ticker_collectors")
    collect_all("us", as_of=AS_OF, runner=FakeBackend({"NVDA": [RuntimeError("x")]}),
                tickers=["AVGO"], funnel=again)
    assert [(e["ticker"], e["code"]) for e in again.emitted] == [("AVGO", "exists")]


@pytest.mark.unit
def test_collect_failure_excludes_only_opportunity_tickers(dirs, tmp_path):
    from pipeline.funnel_events import FunnelEvents

    _brief_dir, pool_dir = dirs
    write_pool(pool_dir)
    fake = FakeBackend({"NVDA": [RuntimeError("a")], "AVGO": [RuntimeError("b")]})
    events = FunnelEvents(tmp_path / "state", "us", AS_OF, "ticker_collectors")
    collect_all("us", as_of=AS_OF, runner=fake, funnel=events)
    assert {e["ticker"]: e["outcome"] for e in events.emitted} == {
        "NVDA": "info", "AVGO": "excluded",
    }


@pytest.mark.unit
def test_collect_records_the_stale_pool_opportunity_drop(dirs, tmp_path):
    from pipeline.funnel_events import read_events

    _brief_dir, pool_dir = dirs
    write_pool(pool_dir, date_str="2026-08-01")  # gap 7 > cap 3 ⇒ absent
    (pool_dir / "core.us.yaml").write_text("- ticker: NVDA\n  note: holding\n", encoding="utf-8")
    collect_all("us", as_of=AS_OF, runner=FakeBackend({"NVDA": [make_ticker_brief(ticker="NVDA")]}))
    # Default emitter: TRADINGAGENTS_STATE_DIR from the fixture.
    events = read_events(tmp_path / "state", "us", AS_OF)
    assert {(e["ticker"], e["code"]) for e in events} == {
        ("NVDA", "written"),
        ("AVGO", "opportunity-dropped-stale-pool"),
    }

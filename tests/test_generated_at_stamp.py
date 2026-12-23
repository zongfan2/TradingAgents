"""Collector-stamped ``generated_at`` and slot-aware macro prompts.

Contracts: specs/macro-brief-data-contract.md and
specs/ticker-brief-data-contract.md "Timestamp provenance". Fully offline:
fake runners and a fixed clock; the model's own ``generated_at`` (a
fabricated future one included) never reaches disk.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from pipeline import macro_collector, ticker_collector
from pipeline.contracts import briefs
from pipeline.contracts.base import ContractError
from pipeline.prompts import SESSION_BLOCKS, render_macro_prompt, session_block
from tests.test_macro_collector import FakeRunner, make_brief
from tests.test_ticker_collector import FakeBackend, make_ticker_brief, write_pool

AS_OF = date(2026, 8, 8)
NOW = datetime(2026, 8, 8, 12, 31, 7, tzinfo=timezone.utc)
FUTURE = "2099-01-01T00:00:00Z"  # a model clock "after evaluation"


class Clock:
    def __init__(self, *moments):
        self.moments = list(moments) or [NOW]
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.moments[min(self.calls, len(self.moments)) - 1]


def frontmatter_generated_at(text):
    data, _body, errors = briefs.split_frontmatter(text)
    assert not errors
    return data["generated_at"]


# ---------------------------------------------------------------------------
# stamp_generated_at (contract helper)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_stamp_replaces_only_the_generated_at_line():
    text = make_brief(generated_at=FUTURE)
    stamped = briefs.stamp_generated_at(text, NOW)
    assert stamped == text.replace(f"generated_at: {FUTURE}", "generated_at: 2026-08-08T12:31:07Z")
    meta, body = briefs.parse_macro_brief(stamped)
    assert meta.generated_at == NOW
    assert body == briefs.split_frontmatter(text)[1]  # body byte-identical


@pytest.mark.unit
def test_stamp_normalizes_any_aware_clock_to_utc_and_refuses_naive():
    eastern = timezone(timedelta(hours=-5))
    stamped = briefs.stamp_generated_at(make_brief(), datetime(2026, 8, 8, 7, 31, 7, tzinfo=eastern))
    assert "generated_at: 2026-08-08T12:31:07Z\n" in stamped
    with pytest.raises(ValueError):
        briefs.stamp_generated_at(make_brief(), datetime(2026, 8, 8, 12, 31))


@pytest.mark.unit
@pytest.mark.parametrize("mutate", [
    lambda t: t.replace("generated_at: 2026-08-08T12:30:00Z\n",
                        "generated_at: 2026-08-08T12:30:00Z\ngenerated_at: 2099-01-01T00:00:00Z\n"),  # duplicate
    lambda t: t.replace("generated_at:", '"generated_at":'),  # quoted key
    lambda t: t.replace("generated_at:", "  generated_at:"),  # indented
    lambda t: t.replace("generated_at: 2026-08-08T12:30:00Z\n", ""),  # missing
    lambda t: t.replace("generated_at: 2026-08-08T12:30:00Z",
                        "generated_at: >\n  2099-01-01T00:00:00Z"),  # block scalar
    lambda t: t.replace("generator:", "# generated at by the model\ngenerator:"),  # second mention
    lambda t: t.replace("generated_at: 2026-08-08T12:30:00Z", "generated_at: &t 2026-08-08T12:30:00Z")
               .replace("generator: claude-deep-search", "generator: *t"),  # alias reuse
    lambda t: t.replace("---\n", "", 1),  # no frontmatter
])
def test_stamp_rejects_ambiguous_or_malformed_keys(mutate):
    with pytest.raises(ContractError) as info:
        briefs.stamp_generated_at(mutate(make_brief()), NOW)
    assert info.value.errors == [briefs.STAMP_ERROR]


# ---------------------------------------------------------------------------
# Macro collector
# ---------------------------------------------------------------------------


@pytest.fixture
def macro_dir(tmp_path, monkeypatch):
    directory = tmp_path / "macro_briefs"
    monkeypatch.setenv(macro_collector.MACRO_BRIEF_DIR_ENV, str(directory))
    monkeypatch.delenv(macro_collector.S3_URI_ENV, raising=False)
    monkeypatch.setenv("TRADINGAGENTS_COLLECT_BACKEND", "claude")
    return directory


@pytest.mark.unit
def test_macro_future_model_time_is_replaced_by_the_collector_clock(macro_dir):
    clock = Clock()
    result = macro_collector.collect("us", as_of=AS_OF, runner=FakeRunner([make_brief(generated_at=FUTURE)]),
                                     clock=clock)
    text = result.path.read_text(encoding="utf-8")
    assert frontmatter_generated_at(text) == NOW
    assert FUTURE not in text
    assert clock.calls == 1  # stamped once, after acceptance
    assert text == make_brief(generated_at="2026-08-08T12:31:07Z")


@pytest.mark.unit
def test_macro_ambiguous_timestamp_takes_the_normal_retry(macro_dir):
    duplicated = make_brief(generated_at=FUTURE).replace(
        f"generated_at: {FUTURE}\n", f"generated_at: {FUTURE}\ngenerated_at: 2026-08-08T12:30:00Z\n")
    runner = FakeRunner([duplicated, make_brief(generated_at=FUTURE)])
    result = macro_collector.collect("us", as_of=AS_OF, runner=runner, clock=Clock())
    assert result.attempts == 2
    assert briefs.STAMP_ERROR in runner.calls[1][1]  # the error fed back
    assert frontmatter_generated_at(result.path.read_text(encoding="utf-8")) == NOW


@pytest.mark.unit
def test_macro_invalid_or_naive_model_time_is_a_validation_error(macro_dir):
    runner = FakeRunner([make_brief(generated_at="yesterday"), make_brief(generated_at="2026-08-08T12:30:00")])
    with pytest.raises(macro_collector.CollectorError, match="validation failed after retry"):
        macro_collector.collect("us", as_of=AS_OF, runner=runner, clock=Clock())
    assert not (macro_dir / "2026-08-08.us.md").exists()  # nothing partial published


@pytest.mark.unit
def test_macro_force_archives_the_prior_stamped_revision_unchanged(macro_dir):
    earlier = datetime(2026, 8, 8, 11, 0, tzinfo=timezone.utc)
    first = macro_collector.collect("us", as_of=AS_OF, runner=FakeRunner([make_brief(generated_at=FUTURE)]),
                                    clock=Clock(earlier))
    first_bytes = first.path.read_text(encoding="utf-8")
    macro_collector.collect("us", as_of=AS_OF, force=True,
                            runner=FakeRunner([make_brief(generated_at=FUTURE)]), clock=Clock())
    archived = macro_dir / "archive" / "2026-08-08.us.2026-08-08T11:00:00Z.md"
    assert archived.read_text(encoding="utf-8") == first_bytes  # prior record intact
    assert frontmatter_generated_at(first.path.read_text(encoding="utf-8")) == NOW


@pytest.mark.unit
def test_macro_existing_brief_is_never_rewritten(macro_dir):
    """Historical records stay as written: a non-force run never touches them."""
    macro_dir.mkdir(parents=True)
    old = make_brief(generated_at=FUTURE)  # a legacy model-stamped file
    (macro_dir / "2026-08-08.us.md").write_text(old, encoding="utf-8")
    result = macro_collector.collect("us", as_of=AS_OF, runner=FakeRunner([]), clock=Clock())
    assert result.outcome == "skipped"
    assert result.path.read_text(encoding="utf-8") == old


# ---------------------------------------------------------------------------
# Ticker collector
# ---------------------------------------------------------------------------


@pytest.fixture
def ticker_dirs(tmp_path, monkeypatch):
    brief_dir, pool_dir = tmp_path / "ticker_briefs", tmp_path / "pools"
    monkeypatch.setenv("TRADINGAGENTS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("TRADINGAGENTS_TICKER_BRIEF_DIR", str(brief_dir))
    monkeypatch.setenv("TRADINGAGENTS_POOL_DIR", str(pool_dir))
    monkeypatch.setenv("TRADINGAGENTS_COLLECT_BACKEND", "claude")
    write_pool(pool_dir, core=("NVDA",), opportunity=())
    return brief_dir


@pytest.mark.unit
def test_ticker_future_model_time_is_replaced_including_retries(ticker_dirs, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ticker_collector, "utc_now", clock)
    bad = make_ticker_brief(generated_at=FUTURE).replace("generated_at:", "'generated_at':")
    fake = FakeBackend({"NVDA": [bad, make_ticker_brief(generated_at=FUTURE)]})
    summary = ticker_collector.collect_all("us", as_of=AS_OF, runner=fake)
    assert summary.written == 1
    assert briefs.STAMP_ERROR in fake.prompts_for("NVDA")[1]
    text = (ticker_dirs / "NVDA" / "2026-08-08.md").read_text(encoding="utf-8")
    assert frontmatter_generated_at(text) == NOW and FUTURE not in text
    assert clock.calls == 2  # once per accepted attempt: the stamp-failed one and the published one


# ---------------------------------------------------------------------------
# Slot-aware session prompts
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_default_slot_blocks_are_unchanged():
    assert session_block("us", "08:30") == SESSION_BLOCKS["us"]
    assert "08:30 America/New_York" in SESSION_BLOCKS["us"]
    assert "at or after this run" in SESSION_BLOCKS["us"]


@pytest.mark.unit
def test_us_slot_override_moves_the_focus_but_not_the_release_time(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_SLOT_TIME_US", "09:15")
    prompt = render_macro_prompt(AS_OF, "us", "claude-deep-search")
    assert "pre-US-open, 09:15 America/New_York" in prompt
    assert "08:30 America/New_York" not in prompt
    assert "key economic releases land at 08:30 ET, before this 09:15 ET run" in prompt
    assert "at or after this run" not in prompt
    early = session_block("us", "07:45")
    assert "07:45 America/New_York" in early and "08:30 ET, at or after this run" in early


@pytest.mark.unit
def test_cn_slot_override_and_collector_use_the_configured_slot(macro_dir, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_SLOT_TIME_CN", "07:50")
    runner = FakeRunner([make_brief(session="cn")])
    macro_collector.collect("cn", as_of=AS_OF, runner=runner, clock=Clock())
    prompt = runner.calls[0][1]
    assert "pre-Asia-open, 07:50 Asia/Shanghai" in prompt and "08:30 Asia/Shanghai" not in prompt
    with pytest.raises(ValueError):
        session_block("us", "8:30")

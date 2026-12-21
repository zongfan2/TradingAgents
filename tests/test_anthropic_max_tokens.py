"""An explicit output ceiling for Claude and visible truncation (specs/llm-cost.md R15)."""

import json
import logging

import pytest
from langchain_core.messages import AIMessage

from pipeline import analysis_runner as ar, orchestrator
from pipeline.llm_routing import CLAUDE, DEEPSEEK, OPENAI
from pipeline.llm_usage import UsageCallback, read_usage, truncated_outputs
from tests.test_analysis_runner import FakeChild, read_records, run
from tests.test_anthropic_prompt_cache import _built_graph
from tests.test_llm_cost import _result, _slot, usage_row
from tests.test_orchestrator import (
    SLOT_DATE,
    FakeRunner,
    analysis_summary,
    make_config,
    read_status,
    recording_notifier,
    run_default_slot,
    ticker_summary,
    write_eval,
)
from tradingagents.llm_clients import anthropic_client as mod

# ---------------------------------------------------------------------------
# The ceiling reaches every Anthropic client of the graph
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_the_anthropic_client_sends_the_configured_ceiling(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    llm = mod.AnthropicClient("claude-haiku-5-5", max_tokens=16000, effort="low").get_llm()
    assert llm._get_request_payload([("human", "Analyse NVDA.")])["max_tokens"] == 16000


@pytest.mark.unit
@pytest.mark.parametrize("value", [16000, "16000"])
def test_every_anthropic_client_of_the_graph_gets_the_ceiling(monkeypatch, tmp_path, value):
    _graph, built = _built_graph(monkeypatch, tmp_path, anthropic_quick_prompt_cache=True,
                                 anthropic_max_tokens=value)
    # deep (PM), quick (researchers, debaters, trader), the analysts' cached
    # client and the Research Manager's own model.
    assert len(built) == 4
    assert {k["model"] for k in built} == {"claude-opus-5-5", "claude-haiku-5-5", "claude-sonnet-5-5"}
    assert all(k["max_tokens"] == 16000 for k in built)
    assert all("effort" in k for k in built)  # the per-role knobs still travel with it


@pytest.mark.unit
def test_without_the_setting_the_clients_keep_their_own_default(monkeypatch, tmp_path):
    _graph, built = _built_graph(monkeypatch, tmp_path)
    assert built and not any("max_tokens" in k for k in built)
    _graph, built = _built_graph(monkeypatch, tmp_path, anthropic_max_tokens="")
    assert built and not any("max_tokens" in k for k in built)


@pytest.mark.unit
def test_other_providers_never_receive_the_anthropic_ceiling(monkeypatch, tmp_path):
    _graph, built = _built_graph(monkeypatch, tmp_path, llm_provider="openai", anthropic_max_tokens=16000,
                                 deep_think_llm="gpt-6.1-sol", quick_think_llm="gpt-6-luna",
                                 research_manager_llm=None)
    assert built and not any("max_tokens" in k for k in built)


@pytest.mark.unit
@pytest.mark.parametrize("value", ["junk", True, 0, -5, "0", 1.5])
def test_a_bad_ceiling_fails_graph_construction(monkeypatch, tmp_path, value):
    with pytest.raises(ValueError, match="anthropic_max_tokens"):
        _built_graph(monkeypatch, tmp_path, anthropic_max_tokens=value)


@pytest.mark.unit
def test_the_env_var_reaches_the_config():
    from tradingagents.default_config import DEFAULT_CONFIG, _apply_env_overrides

    assert DEFAULT_CONFIG["anthropic_max_tokens"] is None  # upstream default: the client's own
    resolved = _apply_env_overrides({"anthropic_max_tokens": None},
                                    {"TRADINGAGENTS_ANTHROPIC_MAX_TOKENS": "16000"})
    assert resolved["anthropic_max_tokens"] == "16000"  # coerced at graph construction


# ---------------------------------------------------------------------------
# Profiles and the config digest
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_the_claude_profile_sets_16000_and_the_others_clear_it():
    assert CLAUDE.env["TRADINGAGENTS_ANTHROPIC_MAX_TOKENS"] == "16000"
    for profile in (OPENAI, DEEPSEEK):
        assert profile.env["TRADINGAGENTS_ANTHROPIC_MAX_TOKENS"] == ""


@pytest.mark.unit
def test_the_ceiling_is_in_the_claude_digest_and_absent_elsewhere(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_ANTHROPIC_MAX_TOKENS", "4096")  # a stray .env value
    claude = ar.effective_analysis_config(CLAUDE.env)["graph"]
    assert claude["anthropic_max_tokens"] == "16000"
    for profile in (OPENAI, DEEPSEEK):
        # Cleared and omitted when unset: those profiles keep their digests.
        assert "anthropic_max_tokens" not in ar.effective_analysis_config(profile.env)["graph"]


# ---------------------------------------------------------------------------
# The usage ledger counts responses cut at the ceiling
# ---------------------------------------------------------------------------


def _message(model, **meta):
    return AIMessage(content="x", response_metadata={"model_name": model, **meta},
                     usage_metadata={"input_tokens": 100, "output_tokens": 50, "total_tokens": 150})


@pytest.mark.unit
def test_the_usage_callback_counts_responses_at_the_ceiling():
    cb = UsageCallback()
    cb.on_llm_end(_result(_message("claude-haiku-5-5", stop_reason="max_tokens"),
                          _message("claude-haiku-5-5", stop_reason="end_turn"),
                          _message("claude-haiku-5-5", stop_reason="tool_use")))
    cb.on_llm_end(_result(_message("claude-haiku-5-5", stop_reason="max_tokens")))
    cb.on_llm_end(_result(_message("deepseek-flash", finish_reason="length"),
                          _message("deepseek-flash", finish_reason="stop")))
    cb.on_llm_end(_result(_message("claude-opus-5-5")))  # no stop reason reported
    summary = cb.summary()
    assert summary["claude-haiku-5-5"]["truncated"] == 2 and summary["claude-haiku-5-5"]["calls"] == 4
    assert summary["deepseek-flash"]["truncated"] == 1
    assert summary["claude-opus-5-5"]["truncated"] == 0  # the column is always written
    assert truncated_outputs(summary) == 3


@pytest.mark.unit
def test_truncated_outputs_reads_old_and_malformed_rows_as_zero():
    assert truncated_outputs(None) == 0 and truncated_outputs({}) == 0
    assert truncated_outputs(usage_row("claude-haiku-5-5")) == 0  # a row written before R15
    assert truncated_outputs({"a": {"truncated": "junk"}, "b": "not a row", "c": {"truncated": -2},
                              "d": {"truncated": 2}}) == 2


# ---------------------------------------------------------------------------
# The runner reports it per run and per slot
# ---------------------------------------------------------------------------


class TruncatingChild(FakeChild):
    """FakeChild whose AAA run reports two responses cut at the ceiling."""

    def __call__(self, spec, timeout):
        result = super().__call__(spec, timeout)
        row = usage_row("claude-haiku-5-5", cost=0.1)
        if spec.ticker == "AAA":
            row["claude-haiku-5-5"]["truncated"] = 2
        return ar.ChildResult(result.returncode, result.payload, result.error, usage=row)


@pytest.mark.unit
def test_the_runner_reports_truncated_runs(tmp_path, caplog):
    config, resolvers = _slot(tmp_path)
    settings = ar.RunnerSettings(ab_pairing="off", llm_routing="claude-first")
    with caplog.at_level(logging.WARNING, logger="pipeline.analysis_runner"):
        outcome, emitted = run(config, resolvers, TruncatingChild(), settings=settings)
    by_ticker = {line["ticker"]: line for line in emitted}
    assert by_ticker["AAA"]["truncated_outputs"] == 2 and by_ticker["BBB"]["truncated_outputs"] == 0
    assert outcome.summary["truncated_runs"] == 1 and outcome.summary["truncated_outputs"] == 2
    assert any("output ceiling" in r.getMessage() and "AAA" in r.getMessage() for r in caplog.records)
    usage = {u["ticker"]: u for u in read_usage(config.state_dir)}
    assert usage["AAA"]["models"]["claude-haiku-5-5"]["truncated"] == 2
    assert {r.decision for r in read_records(config)} == {"BUY"}  # the run's outcome is unchanged


# ---------------------------------------------------------------------------
# The orchestrator makes it visible
# ---------------------------------------------------------------------------


def _summary_with(**extra):
    summary = json.loads(analysis_summary())
    summary.update(extra)
    return json.dumps(summary) + "\n"


@pytest.mark.unit
def test_truncation_alone_makes_the_analysis_component_warn():
    R = orchestrator.RunResult
    status, error = orchestrator._analysis_runner_outcome(R(0, stdout=_summary_with(truncated_runs=2,
                                                                                     truncated_outputs=5)))
    assert status == "warn"
    assert error == "2 run(s) with truncated LLM output (5 response(s) at the output ceiling)"
    status, error = orchestrator._analysis_runner_outcome(
        R(0, stdout=_summary_with(errors=1, completed=2, truncated_runs=1, truncated_outputs=1)))
    assert status == "warn" and "1 ERROR row(s)" in error and "1 run(s) with truncated LLM output" in error
    # A summary written before R15 (no keys) or with none truncated stays ok.
    assert orchestrator._analysis_runner_outcome(R(0, stdout=analysis_summary() + "\n")) == ("ok", None)
    assert orchestrator._analysis_runner_outcome(
        R(0, stdout=_summary_with(truncated_runs=0, truncated_outputs=0))) == ("ok", None)


@pytest.mark.unit
def test_the_end_of_slot_summary_names_truncated_runs(tmp_path):
    config = make_config(tmp_path)
    write_eval(config, "us", SLOT_DATE)
    runner = FakeRunner({
        "ticker_collectors": orchestrator.RunResult(0, stdout=ticker_summary() + "\n"),
        "analysis_runner": orchestrator.RunResult(0, stdout=_summary_with(truncated_runs=2,
                                                                          truncated_outputs=3)),
    })
    notifier, sent = recording_notifier()
    assert run_default_slot(config, "us", runner, notifier=notifier) == 0
    record = read_status(config, "us")["components"]["analysis_runner"]
    assert record["status"] == "warn" and "truncated LLM output" in record["error"]
    summary_msg = next(m for m in (" ".join(argv) for argv in sent) if "slot us" in m)
    assert "truncated LLM output in 2 run(s) (3 response(s))" in summary_msg
    # And a clean slot says nothing about it.
    config = make_config(tmp_path / "clean")
    write_eval(config, "us", SLOT_DATE)
    runner = FakeRunner({
        "ticker_collectors": orchestrator.RunResult(0, stdout=ticker_summary() + "\n"),
        "analysis_runner": orchestrator.RunResult(0, stdout=analysis_summary() + "\n"),
    })
    notifier, sent = recording_notifier()
    assert run_default_slot(config, "us", runner, notifier=notifier) == 0
    summary_msg = next(m for m in (" ".join(argv) for argv in sent) if "slot us" in m)
    assert "truncated" not in summary_msg

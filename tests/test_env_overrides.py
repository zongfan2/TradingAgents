"""Tests for TRADINGAGENTS_* env-var overlay onto DEFAULT_CONFIG."""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

import tradingagents.default_config as default_config_module


def _reload_with_env(monkeypatch, **overrides):
    """Set/clear env vars then reload default_config to re-evaluate DEFAULT_CONFIG."""
    for key in list(default_config_module._ENV_OVERRIDES):
        monkeypatch.delenv(key, raising=False)
    for key, val in overrides.items():
        monkeypatch.setenv(key, val)
    return importlib.reload(default_config_module)


def test_no_env_uses_built_in_defaults(monkeypatch):
    dc = _reload_with_env(monkeypatch)
    assert dc.DEFAULT_CONFIG["llm_provider"] == "openai"
    assert dc.DEFAULT_CONFIG["deep_think_llm"] == "gpt-5.5"
    assert dc.DEFAULT_CONFIG["quick_think_llm"] == "gpt-5.4-mini"
    assert dc.DEFAULT_CONFIG["backend_url"] is None
    assert dc.DEFAULT_CONFIG["max_debate_rounds"] == 1
    assert dc.DEFAULT_CONFIG["checkpoint_enabled"] is False


def test_string_overrides(monkeypatch):
    dc = _reload_with_env(
        monkeypatch,
        TRADINGAGENTS_LLM_PROVIDER="google",
        TRADINGAGENTS_DEEP_THINK_LLM="gemini-3-pro-preview",
        TRADINGAGENTS_QUICK_THINK_LLM="gemini-3-flash-preview",
        TRADINGAGENTS_LLM_BACKEND_URL="https://example.invalid/v1",
        TRADINGAGENTS_OUTPUT_LANGUAGE="Chinese",
    )
    assert dc.DEFAULT_CONFIG["llm_provider"] == "google"
    assert dc.DEFAULT_CONFIG["deep_think_llm"] == "gemini-3-pro-preview"
    assert dc.DEFAULT_CONFIG["quick_think_llm"] == "gemini-3-flash-preview"
    assert dc.DEFAULT_CONFIG["backend_url"] == "https://example.invalid/v1"
    assert dc.DEFAULT_CONFIG["output_language"] == "Chinese"


def test_int_coercion(monkeypatch):
    dc = _reload_with_env(
        monkeypatch,
        TRADINGAGENTS_MAX_DEBATE_ROUNDS="3",
        TRADINGAGENTS_MAX_RISK_ROUNDS="2",
    )
    assert dc.DEFAULT_CONFIG["max_debate_rounds"] == 3
    assert isinstance(dc.DEFAULT_CONFIG["max_debate_rounds"], int)
    assert dc.DEFAULT_CONFIG["max_risk_discuss_rounds"] == 2
    assert isinstance(dc.DEFAULT_CONFIG["max_risk_discuss_rounds"], int)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("true", True), ("True", True), ("1", True), ("yes", True), ("on", True),
        ("false", False), ("False", False), ("0", False), ("no", False), ("off", False),
    ],
)
def test_bool_coercion(monkeypatch, raw, expected):
    dc = _reload_with_env(monkeypatch, TRADINGAGENTS_CHECKPOINT_ENABLED=raw)
    assert dc.DEFAULT_CONFIG["checkpoint_enabled"] is expected


def test_reasoning_thinking_overrides(monkeypatch):
    """The provider reasoning/thinking knobs are env-configurable (non-interactive runs)."""
    dc = _reload_with_env(
        monkeypatch,
        TRADINGAGENTS_OPENAI_REASONING_EFFORT="high",
        TRADINGAGENTS_GOOGLE_THINKING_LEVEL="minimal",
        TRADINGAGENTS_ANTHROPIC_EFFORT="low",
    )
    assert dc.DEFAULT_CONFIG["openai_reasoning_effort"] == "high"
    assert dc.DEFAULT_CONFIG["google_thinking_level"] == "minimal"
    assert dc.DEFAULT_CONFIG["anthropic_effort"] == "low"


def test_reasoning_effort_defaults_to_none(monkeypatch):
    """Unset reasoning/thinking knobs stay None so each provider uses its own default."""
    dc = _reload_with_env(monkeypatch)
    assert dc.DEFAULT_CONFIG["openai_reasoning_effort"] is None
    assert dc.DEFAULT_CONFIG["google_thinking_level"] is None
    assert dc.DEFAULT_CONFIG["anthropic_effort"] is None


def test_empty_env_value_is_passthrough(monkeypatch):
    """Empty TRADINGAGENTS_* values must not clobber the built-in default."""
    dc = _reload_with_env(
        monkeypatch,
        TRADINGAGENTS_LLM_PROVIDER="",
        TRADINGAGENTS_MAX_DEBATE_ROUNDS="",
    )
    assert dc.DEFAULT_CONFIG["llm_provider"] == "openai"
    assert dc.DEFAULT_CONFIG["max_debate_rounds"] == 1


def test_invalid_int_raises(monkeypatch):
    """Garbage int values should surface a ValueError at import, not silently misconfigure."""
    monkeypatch.setenv("TRADINGAGENTS_MAX_DEBATE_ROUNDS", "not-a-number")
    with pytest.raises(ValueError, match="TRADINGAGENTS_MAX_DEBATE_ROUNDS"):
        importlib.reload(default_config_module)
    # Restore module state for subsequent tests in this process
    monkeypatch.delenv("TRADINGAGENTS_MAX_DEBATE_ROUNDS", raising=False)
    importlib.reload(default_config_module)


@pytest.mark.parametrize("bad", ["treu", "flase", "maybe", "2", "enabled"])
def test_invalid_bool_raises(monkeypatch, bad):
    """A misspelled boolean must fail loudly (like ints) instead of silently False."""
    monkeypatch.setenv("TRADINGAGENTS_CHECKPOINT_ENABLED", bad)
    with pytest.raises(ValueError, match="TRADINGAGENTS_CHECKPOINT_ENABLED"):
        importlib.reload(default_config_module)
    monkeypatch.delenv("TRADINGAGENTS_CHECKPOINT_ENABLED", raising=False)
    importlib.reload(default_config_module)


@pytest.mark.parametrize("variant", ["brief", "Brief", " BRIEF "])
def test_macro_source_env_normalizes(monkeypatch, variant):
    """The enum-like macro_source override is case/whitespace-normalized."""
    dc = _reload_with_env(monkeypatch, TRADINGAGENTS_MACRO_SOURCE=variant)
    assert dc.DEFAULT_CONFIG["macro_source"] == "brief"


@pytest.mark.parametrize("bad", ["briefs", "feed", "deep-search", "true"])
def test_invalid_macro_source_raises(monkeypatch, bad):
    """A typo'd A/B arm must fail at startup, not silently select the other arm."""
    monkeypatch.setenv("TRADINGAGENTS_MACRO_SOURCE", bad)
    with pytest.raises(ValueError, match="TRADINGAGENTS_MACRO_SOURCE"):
        importlib.reload(default_config_module)
    monkeypatch.delenv("TRADINGAGENTS_MACRO_SOURCE", raising=False)
    importlib.reload(default_config_module)


@pytest.mark.parametrize("variant", ["brief", "Brief", " BRIEF "])
def test_ticker_source_env_normalizes(monkeypatch, variant):
    """The enum-like ticker_source override is case/whitespace-normalized."""
    dc = _reload_with_env(monkeypatch, TRADINGAGENTS_TICKER_SOURCE=variant)
    assert dc.DEFAULT_CONFIG["ticker_source"] == "brief"


@pytest.mark.parametrize("bad", ["briefs", "feed", "deep-search", "true"])
def test_invalid_ticker_source_raises(monkeypatch, bad):
    """A typo'd A/B arm must fail at startup, not silently select the other arm."""
    monkeypatch.setenv("TRADINGAGENTS_TICKER_SOURCE", bad)
    with pytest.raises(ValueError, match="TRADINGAGENTS_TICKER_SOURCE"):
        importlib.reload(default_config_module)
    monkeypatch.delenv("TRADINGAGENTS_TICKER_SOURCE", raising=False)
    importlib.reload(default_config_module)


def test_ticker_source_defaults_to_feeds(monkeypatch):
    """Prime directive: without env overrides both arms sit on upstream behavior."""
    dc = _reload_with_env(monkeypatch)
    assert dc.DEFAULT_CONFIG["ticker_source"] == "feeds"
    assert dc.DEFAULT_CONFIG["macro_source"] == "feeds"
    assert dc.DEFAULT_CONFIG["polymarket_enabled"] is True


@pytest.mark.parametrize(
    "raw,expected", [("false", False), ("0", False), ("true", True), ("on", True)]
)
def test_polymarket_enabled_env_coerces_bool(monkeypatch, raw, expected):
    dc = _reload_with_env(monkeypatch, TRADINGAGENTS_POLYMARKET_ENABLED=raw)
    assert dc.DEFAULT_CONFIG["polymarket_enabled"] is expected


def test_invalid_polymarket_enabled_raises(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_POLYMARKET_ENABLED", "maybe")
    with pytest.raises(ValueError, match="TRADINGAGENTS_POLYMARKET_ENABLED"):
        importlib.reload(default_config_module)
    monkeypatch.delenv("TRADINGAGENTS_POLYMARKET_ENABLED", raising=False)
    importlib.reload(default_config_module)


def test_ticker_brief_dir_env_override(monkeypatch):
    """ticker_brief_dir follows the macro_brief_dir direct-getenv pattern."""
    monkeypatch.setenv("TRADINGAGENTS_TICKER_BRIEF_DIR", "/tmp/tb-override")
    dc = importlib.reload(default_config_module)
    assert dc.DEFAULT_CONFIG["ticker_brief_dir"] == "/tmp/tb-override"
    monkeypatch.delenv("TRADINGAGENTS_TICKER_BRIEF_DIR", raising=False)
    dc = importlib.reload(default_config_module)
    assert dc.DEFAULT_CONFIG["ticker_brief_dir"].endswith("ticker_briefs")


def test_unknown_env_var_is_ignored(monkeypatch):
    """Env vars outside _ENV_OVERRIDES must not bleed into DEFAULT_CONFIG."""
    dc = _reload_with_env(
        monkeypatch,
        TRADINGAGENTS_NONEXISTENT_KEY="oops",
    )
    assert "nonexistent_key" not in dc.DEFAULT_CONFIG


def test_the_suite_never_starts_from_the_developers_settings():
    """conftest must clear them before a test module can import DEFAULT_CONFIG
    (collection time): one such run wrote to the production fallback log."""
    code = (
        "import tests.conftest, tradingagents.default_config as dc;"
        "print(dc.DEFAULT_CONFIG['ohlcv_fallback'], repr(dc.DEFAULT_CONFIG['ohlcv_fallback_log']))"
    )
    env = {**os.environ, "TRADINGAGENTS_OHLCV_FALLBACK": "alpaca", "TRADINGAGENTS_OHLCV_FALLBACK_LOG": "/x/log"}
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.stdout.split() == ["off", "''"], done.stderr

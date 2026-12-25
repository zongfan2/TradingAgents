import os

_TRADINGAGENTS_HOME = os.path.join(os.path.expanduser("~"), ".tradingagents")

# Single source of truth for env-var → config-key overrides. To expose
# a new config key for environment-based override, add a row here — no
# entry-point script changes required. Coercion is driven by the type
# of the existing default, so users can keep writing plain strings in
# their .env file.
_ENV_OVERRIDES = {
    "TRADINGAGENTS_LLM_PROVIDER":         "llm_provider",
    "TRADINGAGENTS_DEEP_THINK_LLM":       "deep_think_llm",
    "TRADINGAGENTS_QUICK_THINK_LLM":      "quick_think_llm",
    # Model for the Research Manager only (specs/llm-cost.md R9); unset =
    # deep_think_llm. The Portfolio Manager always uses deep_think_llm.
    "TRADINGAGENTS_RESEARCH_MANAGER_LLM": "research_manager_llm",
    "TRADINGAGENTS_LLM_BACKEND_URL":      "backend_url",
    "TRADINGAGENTS_OUTPUT_LANGUAGE":      "output_language",
    "TRADINGAGENTS_MAX_DEBATE_ROUNDS":    "max_debate_rounds",
    "TRADINGAGENTS_MAX_RISK_ROUNDS":      "max_risk_discuss_rounds",
    "TRADINGAGENTS_CHECKPOINT_ENABLED":   "checkpoint_enabled",
    "TRADINGAGENTS_MACRO_SOURCE":         "macro_source",
    "TRADINGAGENTS_TICKER_SOURCE":        "ticker_source",
    "TRADINGAGENTS_POLYMARKET_ENABLED":   "polymarket_enabled",
    "TRADINGAGENTS_BENCHMARK_TICKER":     "benchmark_ticker",
    "TRADINGAGENTS_TEMPERATURE":          "temperature",
    "TRADINGAGENTS_LLM_MAX_RETRIES":      "llm_max_retries",
    # Provider-specific reasoning/thinking knobs (None = each provider's own
    # default). Settable here for non-interactive runs; the CLI also offers an
    # interactive choice, which is skipped when the matching var is set.
    "TRADINGAGENTS_GOOGLE_THINKING_LEVEL":   "google_thinking_level",
    "TRADINGAGENTS_OPENAI_REASONING_EFFORT": "openai_reasoning_effort",
    "TRADINGAGENTS_ANTHROPIC_EFFORT":        "anthropic_effort",
    # Per-role overrides (specs/llm-cost.md R3): the two judging roles and
    # the report/debate roles need different depths. Unset falls back to
    # anthropic_effort.
    "TRADINGAGENTS_ANTHROPIC_DEEP_EFFORT":   "anthropic_deep_effort",
    "TRADINGAGENTS_ANTHROPIC_QUICK_EFFORT":  "anthropic_quick_effort",
    # Automatic prompt caching for the analysts' tool loops on Anthropic
    # (specs/llm-cost.md R12): each turn resends a growing prefix. Off by default.
    "TRADINGAGENTS_ANTHROPIC_QUICK_PROMPT_CACHE": "anthropic_quick_prompt_cache",
    # Output ceiling (max_tokens) for every Anthropic chat client of the graph
    # (specs/llm-cost.md R15). Unset = the client's own default (4096 in
    # langchain-anthropic 1.5), which adaptive thinking can use up mid-report.
    "TRADINGAGENTS_ANTHROPIC_MAX_TOKENS": "anthropic_max_tokens",
    "TRADINGAGENTS_OPENAI_DEEP_REASONING_EFFORT":  "openai_deep_reasoning_effort",
    "TRADINGAGENTS_OPENAI_QUICK_REASONING_EFFORT": "openai_quick_reasoning_effort",
    # DeepSeek V4 thinks by default (effort high); "disabled" turns it off
    # for the quick role only (specs/llm-cost.md R4).
    "TRADINGAGENTS_DEEPSEEK_QUICK_THINKING": "deepseek_quick_thinking",
    # End a pipeline run at the Trader's HOLD when nothing is held: no risk
    # debate, no Portfolio Manager (specs/llm-cost.md R16). Off by default.
    "TRADINGAGENTS_SKIP_FLAT_HOLD": "skip_flat_hold",
    # Opt-in source for an incomplete Yahoo OHLCV frame (specs/ohlcv-fallback.md).
    "TRADINGAGENTS_OHLCV_FALLBACK": "ohlcv_fallback",
    # JSON-lines file each fallback decision is appended to; unset = no log.
    "TRADINGAGENTS_OHLCV_FALLBACK_LOG": "ohlcv_fallback_log",
}


_BOOL_TRUE = ("true", "1", "yes", "on")
_BOOL_FALSE = ("false", "0", "no", "off")

# Enum-like env keys: values are normalized (strip/lower) and must be in the
# allowed set. Same fail-loud policy as _coerce — a typo'd arm name must fail
# at startup, not silently select the other arm (e.g. the macro A/B switch).
_ENV_CHOICES = {
    "macro_source": ("feeds", "brief"),
    "ticker_source": ("feeds", "brief"),
    "deepseek_quick_thinking": ("enabled", "disabled"),
    "ohlcv_fallback": ("off", "alpaca"),
}


def _coerce(value: str, reference):
    """Coerce env-var string to the type of the existing default value.

    Invalid values raise ``ValueError`` rather than silently falling back to a
    default — a misspelled boolean (e.g. ``treu``) or non-numeric int should fail
    loudly at startup, not quietly misconfigure an unattended run.
    """
    if isinstance(reference, bool):
        normalized = value.strip().lower()
        if normalized in _BOOL_TRUE:
            return True
        if normalized in _BOOL_FALSE:
            return False
        raise ValueError(
            f"expected a boolean ({'/'.join(_BOOL_TRUE + _BOOL_FALSE)}), got {value!r}"
        )
    if isinstance(reference, int) and not isinstance(reference, bool):
        return int(value)
    if isinstance(reference, float):
        return float(value)
    return value


def _apply_env_overrides(config: dict, env=None) -> dict:
    """Apply TRADINGAGENTS_* env vars to the config dict in-place.

    ``env`` defaults to the process environment; callers that need the config
    another environment would produce (the analysis runner's per-profile
    config digest) pass that mapping instead."""
    env = os.environ if env is None else env
    for env_var, key in _ENV_OVERRIDES.items():
        raw = env.get(env_var)
        if raw is None or raw == "":
            continue
        try:
            value = _coerce(raw, config.get(key))
            if key in _ENV_CHOICES:
                value = value.strip().lower()
                if value not in _ENV_CHOICES[key]:
                    raise ValueError(
                        f"expected one of {'/'.join(_ENV_CHOICES[key])}, got {raw!r}"
                    )
            config[key] = value
        except ValueError as exc:
            raise ValueError(f"Invalid value for {env_var}: {exc}") from exc
    return config


DEFAULT_CONFIG = _apply_env_overrides({
    "project_dir": os.path.abspath(os.path.join(os.path.dirname(__file__), ".")),
    "results_dir": os.getenv("TRADINGAGENTS_RESULTS_DIR", os.path.join(_TRADINGAGENTS_HOME, "logs")),
    "data_cache_dir": os.getenv("TRADINGAGENTS_CACHE_DIR", os.path.join(_TRADINGAGENTS_HOME, "cache")),
    "memory_log_path": os.getenv("TRADINGAGENTS_MEMORY_LOG_PATH", os.path.join(_TRADINGAGENTS_HOME, "memory", "trading_memory.md")),
    # Optional cap on the number of resolved memory log entries. When set,
    # the oldest resolved entries are pruned once this limit is exceeded.
    # Pending entries are never pruned. None disables rotation entirely.
    "memory_log_max_entries": None,
    # LLM settings
    "llm_provider": "openai",
    "deep_think_llm": "gpt-5.5",
    "quick_think_llm": "gpt-5.4-mini",
    "research_manager_llm": None,       # None = deep_think_llm (R9)
    # When None, each provider's client falls back to its own default endpoint
    # (api.openai.com for OpenAI, generativelanguage.googleapis.com for Gemini, ...).
    # The CLI overrides this per provider when the user picks one. Keeping a
    # provider-specific URL here would leak (e.g. OpenAI's /v1 was previously
    # being forwarded to Gemini, producing malformed request URLs).
    "backend_url": None,
    # Provider-specific thinking configuration
    "google_thinking_level": None,      # "high", "minimal", etc.
    "openai_reasoning_effort": None,    # "medium", "high", "low"
    "anthropic_effort": None,           # "high", "medium", "low"
    "anthropic_deep_effort": None,      # per-role override of anthropic_effort
    "anthropic_quick_effort": None,
    "anthropic_quick_prompt_cache": False,  # top-level cache_control on the analysts' calls
    "anthropic_max_tokens": None,       # None = the Anthropic client's own default (R15)
    "openai_deep_reasoning_effort": None,   # per-role override of openai_reasoning_effort
    "openai_quick_reasoning_effort": None,
    "deepseek_quick_thinking": None,    # None = provider default (on); "disabled"
    # Sampling temperature, forwarded to every provider when set. None leaves
    # each provider at its own default. Lower values reduce run-to-run
    # variation on models that honor it; reasoning models largely ignore it
    # and no setting makes LLM output bit-identical across runs (see README).
    "temperature": None,
    # SDK retry budget forwarded to every provider chat client. None leaves each
    # provider/SDK at its own default (usually 2). Raise it to ride out bursty
    # 429 throttling on rate-limited deployments instead of aborting a run (#1091).
    "llm_max_retries": None,
    # Checkpoint/resume: when True, LangGraph saves state after each node
    # so a crashed run can resume from the last successful step.
    "checkpoint_enabled": False,
    # Output language for analyst reports and final decision
    # Internal agent debate stays in English for reasoning quality
    "output_language": "English",
    # Debate and discussion settings
    "max_debate_rounds": 1,
    "max_risk_discuss_rounds": 1,
    # True ends a TradePlan-mode run at the Trader's HOLD when the runner's
    # position snapshot says nothing is held (specs/llm-cost.md R16).
    "skip_flat_hold": False,
    "max_recur_limit": 100,
    # News / data fetching parameters
    # Increase for longer lookback strategies or to broaden macro coverage;
    # decrease to reduce token usage in agent prompts.
    "news_article_limit": 20,             # max articles per ticker (ticker-news)
    "global_news_article_limit": 10,      # max articles for global/macro news
    "global_news_lookback_days": 7,       # macro news lookback window
    # Search queries used by get_global_news for macro headlines. Extend or
    # replace to broaden geographic / sector coverage.
    "global_news_queries": [
        "Federal Reserve interest rates inflation",
        "S&P 500 earnings GDP economic outlook",
        "geopolitical risk trade war sanctions",
        "ECB Bank of England BOJ central bank policy",
        "oil commodities supply chain energy",
    ],
    # Where an incomplete Yahoo OHLCV frame (sessions without prices, or
    # ending 2+ weekdays before the requested date) is re-read from:
    # "off" keeps upstream's Yahoo-only behavior; "alpaca" uses Alpaca SIP
    # daily bars when they are newer (specs/ohlcv-fallback.md).
    "ohlcv_fallback": "off",
    # Where each incomplete-frame decision (served, failed, not newer, off,
    # ineligible) is appended as one JSON line; "" writes nothing.
    "ohlcv_fallback_log": "",
    # Data vendor configuration
    # Category-level configuration (default for all tools in category).
    # The configured value is the exact vendor chain — requests are NOT silently
    # routed to vendors you didn't choose. For ordered fallback, list several,
    # e.g. "yfinance,alpha_vantage". "default" uses all available vendors.
    "data_vendors": {
        "core_stock_apis": "yfinance",       # Options: alpha_vantage, yfinance
        "technical_indicators": "yfinance",  # Options: alpha_vantage, yfinance
        "fundamental_data": "yfinance",      # Options: alpha_vantage, yfinance
        "news_data": "yfinance",             # Options: alpha_vantage, yfinance
        "macro_data": "fred",                # Options: fred (needs FRED_API_KEY)
        "prediction_markets": "polymarket",  # Options: polymarket (keyless)
        "macro_brief": "local",              # Options: local (reads macro_brief_dir)
        "ticker_brief": "local",             # Options: local (reads ticker_brief_dir)
    },
    # Macro information source for the news analyst: "feeds" = fixed macro
    # queries + FRED (upstream behavior); "brief" = the pre-compiled daily
    # deep-search brief (specs/macro-brief-data-contract.md). A/B switch.
    "macro_source": "feeds",
    # Ticker information source for the news analyst: "feeds" = ticker news
    # API + autonomous search (upstream behavior); "brief" = the pre-compiled
    # per-ticker deep-search brief (specs/ticker-brief-data-contract.md).
    # The A/B protocol moves this together with macro_source as a bundle;
    # independent switching exists for debugging (specs/pipeline-consumption-v2.md).
    "ticker_source": "feeds",
    # Where the offline collector drops daily macro briefs.
    "macro_brief_dir": os.getenv(
        "TRADINGAGENTS_MACRO_BRIEF_DIR", os.path.join(_TRADINGAGENTS_HOME, "macro_briefs")
    ),
    # Where the offline collector drops per-ticker briefs (one subdir per symbol).
    "ticker_brief_dir": os.getenv(
        "TRADINGAGENTS_TICKER_BRIEF_DIR", os.path.join(_TRADINGAGENTS_HOME, "ticker_briefs")
    ),
    # Whether the news analyst binds get_prediction_markets (Polymarket,
    # keyless). Independent of the feeds/brief switches: it stays available in
    # every arm unless disabled here.
    "polymarket_enabled": True,
    # Tool-level configuration (takes precedence over category-level)
    "tool_vendors": {
        # Example: "get_stock_data": "alpha_vantage",  # Override category default
    },
    # Benchmark for alpha calculation in the reflection layer.
    # ``benchmark_ticker`` (when set) overrides the suffix map for all
    # tickers; leave it None to use ``benchmark_map`` for auto-detection
    # based on the ticker's exchange suffix. SPY remains the US default
    # so the reflection label keeps reading "Alpha vs SPY" for US tickers
    # while non-US tickers get their regional index automatically.
    "benchmark_ticker": None,
    "benchmark_map": {
        ".NS":  "^NSEI",       # NSE India (Nifty 50)
        ".BO":  "^BSESN",      # BSE India (Sensex)
        ".T":   "^N225",       # Tokyo (Nikkei 225)
        ".HK":  "^HSI",        # Hong Kong (Hang Seng)
        ".L":   "^FTSE",       # London (FTSE 100)
        ".TO":  "^GSPTSE",     # Toronto (TSX Composite)
        ".AX":  "^AXJO",       # Australia (ASX 200)
        ".SS":  "000001.SS",   # Shanghai (SSE Composite)
        ".SZ":  "399001.SZ",   # Shenzhen (SZSE Component)
        "":     "SPY",         # default for US-listed tickers (no suffix)
    },
})

"""Pipeline-side configuration (specs/orchestrator.md + design-doc config appendix).

Small, typed, env-overridable. The orchestrator and installer read only this
module — they never import ``tradingagents`` (pipeline components must run
without the heavy dependencies). Env override names follow the repo's
``TRADINGAGENTS_*`` convention; the pipeline-only keys here are read directly
from the environment rather than through ``tradingagents.default_config``.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pipeline.claude_cli import EFFORT_CHOICES
from pipeline.common import SESSIONS

#: Orchestrator R1 default per-component subprocess timeouts, in seconds.
#: The fan-out steps (ticker collectors/evaluators) get one aggregate budget.
#: ``pool_builder`` is not pinned by R1 — private default, flagged in review.
DEFAULT_COMPONENT_TIMEOUTS: dict[str, int] = {
    "settle": 900,
    "macro_collector": 1800,
    "macro_evaluator": 1200,
    "pool_builder": 900,
    "ticker_collectors": 2700,
    "ticker_evaluators": 3600,
    "analysis_runner": 7200,
    "execution_adapter": 900,
}

DEFAULT_SLOT_TIME = "08:30"

#: Subscription-backed CLI backends the pipeline can drive.
BACKEND_CHOICES = ("claude", "codex")
#: D20 (2026-10-13, supersedes D19's codex collection default): claude
#: performs both deep-search collection and evaluation, on *different pinned
#: models* — Sonnet 5.5 collects, Opus 5.5 evaluates — so collector/evaluator
#: independence (evaluator R2) is kept at the model level. codex stays
#: selectable per role.
DEFAULT_COLLECT_BACKEND = "claude"
DEFAULT_EVAL_BACKEND = "claude"
#: D20 pinned ``claude -p`` model/effort per role (a bare ``claude -p`` rides
#: the user's interactive default). Eval effort ``medium`` per the 2026-10-14
#: study (docs/2026-10-14-eval-effort-study.md): medium matched high within
#: run-to-run noise and caught 8/8 planted fabrications, at ~60% of the cost.
DEFAULT_CLAUDE_COLLECT_MODEL = "claude-sonnet-5-5"
DEFAULT_CLAUDE_COLLECT_EFFORT = "medium"
DEFAULT_CLAUDE_EVAL_MODEL = "claude-opus-5-5"
DEFAULT_CLAUDE_EVAL_EFFORT = "medium"

logger = logging.getLogger("pipeline.config")

#: A usable webhook URL: https, and no whitespace, control characters or
#: quotes anywhere (a quoted or commented ``.env`` value must not reach the
#: HTTP stack, whose errors would echo the token-bearing path).
_WEBHOOK_URL_RE = re.compile(r"https://[^\s\x00-\x1f\x7f\"'#]+")


def lark_settings_error(url: str | None, secret: str | None) -> str | None:
    """Why the Lark webhook settings are unusable, else ``None``. The reason
    never echoes either value: both are credentials."""
    if url is not None and not _WEBHOOK_URL_RE.fullmatch(url):
        return (
            "lark_webhook_url must be an unquoted https:// URL with no spaces, "
            "comments or control characters"
        )
    if secret is not None and url is None:
        return "lark_webhook_secret is set without lark_webhook_url"
    if secret is not None and (not secret.isprintable() or any(c.isspace() for c in secret)):
        return "lark_webhook_secret contains whitespace or control characters"
    return None


_SLOT_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def parse_slot_time(slot_time: str) -> tuple[int, int]:
    """``"HH:MM"`` (24h, market-local) → ``(hour, minute)``; raises on junk."""
    match = _SLOT_TIME_RE.match(slot_time)
    if not match:
        raise ValueError(f"invalid slot_time {slot_time!r} — expected 'HH:MM' (24h)")
    return int(match.group(1)), int(match.group(2))


@dataclass(frozen=True)
class SessionSchedule:
    """Per-session scheduling knobs (``sessions.{cn,us}.slot_time``).

    ``execution_time`` (us only, market-local ``HH:MM``) defers slot step 7
    to a separate ``orchestrator execute`` job — specs/orchestrator.md
    "Deferred us execution". ``None`` keeps step 7 inline.
    """

    slot_time: str = DEFAULT_SLOT_TIME
    execution_time: str | None = None

    def __post_init__(self) -> None:
        parse_slot_time(self.slot_time)  # validate eagerly
        if self.execution_time is not None:
            parse_slot_time(self.execution_time)


def _default_state_dir() -> Path:
    return Path("~/.tradingagents").expanduser()


def _default_sessions() -> dict[str, SessionSchedule]:
    return {"cn": SessionSchedule(), "us": SessionSchedule()}


@dataclass(frozen=True)
class PipelineConfig:
    """Everything the orchestrator/installer need; nothing more.

    Data directories default to subdirectories of ``state_dir`` (the runtime
    home, ``~/.tradingagents``) so tests get full isolation by overriding a
    single field.
    """

    state_dir: Path = field(default_factory=_default_state_dir)
    macro_brief_dir: Path | None = None
    ticker_brief_dir: Path | None = None
    pool_dir: Path | None = None
    ledger_dir: Path | None = None
    sessions: Mapping[str, SessionSchedule] = field(default_factory=_default_sessions)
    component_timeouts: Mapping[str, int] = field(
        default_factory=lambda: dict(DEFAULT_COMPONENT_TIMEOUTS)
    )
    notifications_enabled: bool = True
    #: Lark/Feishu custom-bot webhook (+ optional signing secret) — a second
    #: notification channel. Credentials: kept out of the repr.
    lark_webhook_url: str | None = field(default=None, repr=False)
    lark_webhook_secret: str | None = field(default=None, repr=False)
    #: The separate Lark trades group's bot (specs/trade-notifications.md
    #: T1); unset = no trade notifications. Credentials: kept out of the repr.
    lark_trades_webhook_url: str | None = field(default=None, repr=False)
    lark_trades_webhook_secret: str | None = field(default=None, repr=False)
    pool_max_staleness_days: int = 3
    #: Web UI port for the installer's always-on webui task (bound to
    #: 127.0.0.1 only — reach it over an SSH tunnel). ``None``: no task.
    webui_port: int | None = None
    python_executable: Path = field(default_factory=lambda: Path(sys.executable))
    #: D19/D20 backend roles: deep-search collection vs evaluation. Validated
    #: eagerly against :data:`BACKEND_CHOICES` — a typo'd backend must fail
    #: loudly at config time, never as a mid-slot CLI error.
    collect_backend: str = DEFAULT_COLLECT_BACKEND
    eval_backend: str = DEFAULT_EVAL_BACKEND
    #: D20 pinned claude models/efforts per role; efforts validated eagerly.
    claude_collect_model: str = DEFAULT_CLAUDE_COLLECT_MODEL
    claude_collect_effort: str = DEFAULT_CLAUDE_COLLECT_EFFORT
    claude_eval_model: str = DEFAULT_CLAUDE_EVAL_MODEL
    claude_eval_effort: str = DEFAULT_CLAUDE_EVAL_EFFORT

    def __post_init__(self) -> None:
        for name in ("collect_backend", "eval_backend"):
            value = getattr(self, name)
            if value not in BACKEND_CHOICES:
                raise ValueError(
                    f"invalid {name} {value!r} — expected one of {sorted(BACKEND_CHOICES)}"
                )
        for name in ("claude_collect_effort", "claude_eval_effort"):
            value = getattr(self, name)
            if value not in EFFORT_CHOICES:
                raise ValueError(
                    f"invalid {name} {value!r} — expected one of {list(EFFORT_CHOICES)}"
                )
        for name in ("claude_collect_model", "claude_eval_model"):
            if not getattr(self, name):
                raise ValueError(f"{name} must not be empty")
        object.__setattr__(self, "state_dir", Path(self.state_dir).expanduser())
        derived = {
            "macro_brief_dir": "macro_briefs",
            "ticker_brief_dir": "ticker_briefs",
            "pool_dir": "pools",
            "ledger_dir": "ledger",
        }
        for name, subdir in derived.items():
            value = getattr(self, name)
            value = self.state_dir / subdir if value is None else Path(value).expanduser()
            object.__setattr__(self, name, value)
        for session in ("cn", "us"):
            if session not in self.sessions:
                raise ValueError(f"sessions config missing required session {session!r}")
        lark_error = lark_settings_error(self.lark_webhook_url, self.lark_webhook_secret)
        if lark_error is not None:
            raise ValueError(lark_error)
        trades_error = lark_settings_error(self.lark_trades_webhook_url, self.lark_trades_webhook_secret)
        if trades_error is not None:
            raise ValueError(f"trades channel: {trades_error}")
        if self.webui_port is not None and not 1024 <= self.webui_port <= 65535:
            raise ValueError(f"webui_port {self.webui_port} — expected 1024..65535")
        if self.sessions["cn"].execution_time is not None:
            raise ValueError("execution_time is us-only — the adapter never runs for cn")


def _env_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_config(env: Mapping[str, str] | None = None) -> PipelineConfig:
    """Build a :class:`PipelineConfig` from defaults + ``TRADINGAGENTS_*`` env.

    ``env`` is injectable for tests; ``None`` reads ``os.environ``.
    """
    if env is None:
        env = os.environ

    def path_or_none(key: str) -> Path | None:
        raw = env.get(key)
        return Path(raw).expanduser() if raw else None

    # A broken Lark setting disables only that channel: it must never stop
    # every scheduled job (the watchdog included) at config load.
    lark_url = (env.get("TRADINGAGENTS_LARK_WEBHOOK_URL") or "").strip() or None
    lark_secret = (env.get("TRADINGAGENTS_LARK_WEBHOOK_SECRET") or "").strip() or None
    lark_error = lark_settings_error(lark_url, lark_secret)
    if lark_error is not None:
        logger.warning("Lark notifications disabled: %s", lark_error)
        lark_url = lark_secret = None
    trades_url = (env.get("TRADINGAGENTS_LARK_TRADES_WEBHOOK_URL") or "").strip() or None
    trades_secret = (env.get("TRADINGAGENTS_LARK_TRADES_WEBHOOK_SECRET") or "").strip() or None
    trades_error = lark_settings_error(trades_url, trades_secret)
    if trades_error is not None:
        logger.warning("Lark trade notifications disabled: %s", trades_error)
        trades_url = trades_secret = None

    # The webui port matters to the installer only: a bad value must never
    # stop every scheduled job at config load either.
    webui_port: int | None = None
    raw_port = (env.get("TRADINGAGENTS_WEBUI_PORT") or "").strip()
    if raw_port:
        try:
            webui_port = int(raw_port)
        except ValueError:
            webui_port = None
        if webui_port is None or not 1024 <= webui_port <= 65535:
            logger.warning(
                "web UI task disabled: TRADINGAGENTS_WEBUI_PORT %r is not a port in 1024..65535",
                raw_port,
            )
            webui_port = None

    sessions = {
        session: SessionSchedule(
            env.get(f"TRADINGAGENTS_SLOT_TIME_{session.upper()}") or DEFAULT_SLOT_TIME,
            # us only: the adapter is us-only, so cn has no execution job.
            execution_time=(
                (env.get("TRADINGAGENTS_EXECUTION_TIME_US") or "").strip() or None
                if session == "us"
                else None
            ),
        )
        for session in ("cn", "us")
    }
    timeouts = dict(DEFAULT_COMPONENT_TIMEOUTS)
    for name in DEFAULT_COMPONENT_TIMEOUTS:
        raw = env.get(f"TRADINGAGENTS_TIMEOUT_{name.upper()}")
        if raw:
            timeouts[name] = int(raw)  # loud on junk — never silently mis-time a component

    def backend(key: str, default: str) -> str:
        # Junk values are rejected by PipelineConfig's eager validation.
        return (env.get(key) or "").strip() or default

    return PipelineConfig(
        state_dir=path_or_none("TRADINGAGENTS_STATE_DIR") or _default_state_dir(),
        macro_brief_dir=path_or_none("TRADINGAGENTS_MACRO_BRIEF_DIR"),
        ticker_brief_dir=path_or_none("TRADINGAGENTS_TICKER_BRIEF_DIR"),
        pool_dir=path_or_none("TRADINGAGENTS_POOL_DIR"),
        ledger_dir=path_or_none("TRADINGAGENTS_LEDGER_DIR"),
        sessions=sessions,
        component_timeouts=timeouts,
        notifications_enabled=_env_bool(env.get("TRADINGAGENTS_NOTIFICATIONS_ENABLED"), True),
        lark_webhook_url=lark_url,
        lark_webhook_secret=lark_secret,
        lark_trades_webhook_url=trades_url,
        lark_trades_webhook_secret=trades_secret,
        pool_max_staleness_days=int(env.get("TRADINGAGENTS_POOL_MAX_STALENESS_DAYS") or 3),
        webui_port=webui_port,
        python_executable=Path(env.get("TRADINGAGENTS_PIPELINE_PYTHON") or sys.executable),
        collect_backend=backend("TRADINGAGENTS_COLLECT_BACKEND", DEFAULT_COLLECT_BACKEND),
        eval_backend=backend("TRADINGAGENTS_EVAL_BACKEND", DEFAULT_EVAL_BACKEND),
        claude_collect_model=backend(
            "TRADINGAGENTS_CLAUDE_COLLECT_MODEL", DEFAULT_CLAUDE_COLLECT_MODEL
        ),
        claude_collect_effort=backend(
            "TRADINGAGENTS_CLAUDE_COLLECT_EFFORT", DEFAULT_CLAUDE_COLLECT_EFFORT
        ),
        claude_eval_model=backend("TRADINGAGENTS_CLAUDE_EVAL_MODEL", DEFAULT_CLAUDE_EVAL_MODEL),
        claude_eval_effort=backend("TRADINGAGENTS_CLAUDE_EVAL_EFFORT", DEFAULT_CLAUDE_EVAL_EFFORT),
    )


#: specs/llm-cost.md R6/R8 — sessions whose slots analyse (and therefore
#: collect and evaluate) their core tickers; default every session.
CORE_ANALYSIS_SESSIONS_ENV = "TRADINGAGENTS_CORE_ANALYSIS_SESSIONS"


def core_analysis_sessions(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The sessions whose core tickers are analysed — shared by the analysis
    runner, the ticker collector and the evaluator so they never disagree.
    Raises ValueError on an unknown session (loud on junk)."""
    env = os.environ if env is None else env
    raw = (env.get(CORE_ANALYSIS_SESSIONS_ENV) or "").strip()
    if not raw:
        return SESSIONS
    sessions = tuple(part.strip().lower() for part in raw.split(",") if part.strip())
    unknown = set(sessions) - set(SESSIONS)
    if unknown:
        raise ValueError(
            f"{CORE_ANALYSIS_SESSIONS_ENV}: {sorted(unknown)} — expected a subset of {sorted(SESSIONS)}"
        )
    return sessions


COLLECT_MAX_SEARCHES_ENV = "TRADINGAGENTS_COLLECT_MAX_SEARCHES"
MACRO_MAX_SEARCHES_ENV = "TRADINGAGENTS_MACRO_MAX_SEARCHES"
POOL_MAX_SEARCHES_ENV = "TRADINGAGENTS_POOL_MAX_SEARCHES"


def _max_searches(name: str, floor: int, why: str, env: Mapping[str, str] | None) -> int | None:
    """A web-search cap setting (specs/llm-cost.md R10/R14): unset, empty or
    ``0`` = no cap; ValueError on junk or a cap below ``floor``."""
    env = os.environ if env is None else env
    raw = (env.get(name) or "").strip()
    if not raw:
        return None
    try:
        cap = int(raw)
    except ValueError:
        raise ValueError(f"{name}: {raw!r} is not an integer") from None
    if cap == 0:
        return None
    if cap < floor:
        raise ValueError(f"{name}: {cap} — need 0 (off) or at least {floor} ({why})")
    return cap


def collect_max_searches(env: Mapping[str, str] | None = None) -> int | None:
    """The per-brief web-search cap for ticker collection (specs/llm-cost.md
    R10); unset, empty or ``0`` = no cap (the original protocol). Raises
    ValueError on junk or a cap below one search per section."""
    return _max_searches(COLLECT_MAX_SEARCHES_ENV, TICKER_BRIEF_SECTIONS, "one search per section", env)


def macro_max_searches(env: Mapping[str, str] | None = None) -> int | None:
    """The macro brief's web-search cap (specs/llm-cost.md R14): unset,
    empty or ``0`` = the original protocol; at least one per section."""
    return _max_searches(MACRO_MAX_SEARCHES_ENV, MACRO_BRIEF_SECTIONS, "one search per section", env)


def pool_max_searches(env: Mapping[str, str] | None = None) -> int | None:
    """The pool nomination's web-search cap (specs/llm-cost.md R14): unset,
    empty or ``0`` = the original prompt; at least R10's floor."""
    return _max_searches(POOL_MAX_SEARCHES_ENV, POOL_MIN_SEARCHES, "the ticker brief's floor", env)


#: Sections of the ticker deep-search brief (prompts/ticker_deep_search.md).
TICKER_BRIEF_SECTIONS = 5
#: Sections of the macro deep-search brief (prompts/macro_deep_search.md).
MACRO_BRIEF_SECTIONS = 7
#: The pool scan has no sections: R14 keeps R10's floor.
POOL_MIN_SEARCHES = 5

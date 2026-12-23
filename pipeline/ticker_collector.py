"""Ticker brief collector — pool-driven per-ticker deep-search briefs.

Spec: ``specs/ticker-brief-collector.md`` (R1–R7); data shape:
``specs/ticker-brief-data-contract.md`` (v1); pool input:
``specs/pool-data-contract.md`` (reader). One invocation reads the session's
pool per the pool contract's reading rule (R1 — newest file ≤ date, staleness
warning, ``pool_max_staleness_days`` cap with ``core.<session>.yaml``
fallback), renders the per-ticker deep-search prompt with the pool entry's
catalyst seed (R2), fans out over ``core ∪ opportunity`` through a
subscription CLI backend under a concurrency cap (R3), validates each brief in
full collector mode with a single errors-appended retry (R4), and atomically
writes ``<ticker_brief_dir>/<TICKER>/YYYY-MM-DD.md`` — archiving any displaced
revision first (R5). One ticker's failure never aborts the rest; stdout ends
with one JSON summary line and partial success is exit 0 (R6). Every ticker
appends one line to ``ticker_briefs/collector.log`` (R7).

CLI::

    python -m pipeline.ticker_collector --session cn|us [--date YYYY-MM-DD]
                                        [--tickers NVDA,AVGO]
                                        [--backend claude|codex] [--force]

Exit codes: ``0`` when ≥ 1 brief was written, ≥ 1 ticker was skipped (its
brief already exists on disk — R5 idempotence means the day's coverage is
there), or nothing failed; ``1`` only when **every** requested ticker failed
or the pool file was unreadable (R6's letter: skips are satisfied coverage,
so a skip+fail rerun mix is still partial success); ``2`` usage; ``3`` — the
distinct R1 exit — when even the core-yaml fallback yields no tickers;
``130`` interrupted.

The backend subprocess boundary is injectable (``runner`` callable) so tests
run fully offline.
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import math
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from pipeline import news_feed as news_feed_module, price_tape as price_tape_module
from pipeline.claude_cli import (
    EnvelopeError,
    call_env,
    collect_command,
    collect_failed,
    collect_generator,
    collect_output,
    failure_stdout,
    subscription_exit_active,
    subscription_exit_backend_error,
    timeout_stdout,
)
from pipeline.common import (
    LOG_FIELD_SEPARATOR,
    SESSIONS,
    archive_existing,
    atomic_write,
    locked_append,
    render_template,
    session_date,
    session_for_ticker,
    to_utc_iso,
)
from pipeline.config import collect_max_searches, core_analysis_sessions, load_config
from pipeline.contracts.base import ContractError
from pipeline.contracts.briefs import (
    _IMPACT_RE,  # the validator's own final-line rule: one definition of "canonical"
    TickerBriefMeta,
    parse_ticker_brief,
    reconcile_sources_count,
    split_frontmatter,
    stamp_generated_at,
    validate_ticker_brief_path,
)
from pipeline.contracts.pool import PoolReadResult, read_pool
from pipeline.funnel_events import FunnelEvents, best_effort
from pipeline.llm_routing import dotenv_only_refusal
from pipeline.prompts import PROMPTS_DIR

logger = logging.getLogger("pipeline.ticker_collector")

# ---------------------------------------------------------------------------
# Configuration surface
# ---------------------------------------------------------------------------

TICKER_PROMPT_TEMPLATE = PROMPTS_DIR / "ticker_deep_search.md"
COLLECTOR_LOG_NAME = "collector.log"

#: Design-doc config key ``ticker_collect_concurrency`` (default 3). The key
#: is not yet in :class:`pipeline.config.PipelineConfig` (off-limits in this
#: change set), so it is resolved privately: explicit argument, else this env
#: var, else the default. Flagged for hoisting into the shared config.
DEFAULT_TICKER_COLLECT_CONCURRENCY = 3
CONCURRENCY_ENV = "TRADINGAGENTS_TICKER_COLLECT_CONCURRENCY"

#: R2/R3: generator identity written into the brief per invoked backend.
#: Private copies of the macro collector's backend seam (same commands, same
#: stdin-prompt convention) — candidates for a shared ``pipeline.backends``
#: helper once an integrator can touch shared modules.
GENERATORS = {
    "claude": "claude-deep-search",
    "codex": "codex-deep-search",
}

#: Default backend commands; the rendered prompt is piped on stdin.
#: ``--skip-git-repo-check``: codex exec refuses to run outside a trusted git
#: worktree, and orchestrated components inherit an arbitrary cwd — without
#: it the codex path dies before searching (codex is selectable per D20).
#: Deliberately no ``--model`` (unlike the evaluator's pinned gpt-5.6-terra):
#: collection deep searches ride the codex CLI's user-configured default
#: model, and the generator id stays the CLI-level ``codex-deep-search``.
#: The claude command is built per call from the D20 pinned collect
#: model/effort (:func:`pipeline.claude_cli.collect_command`).
BACKEND_COMMANDS = {
    "codex": ("codex", "exec", "-c", "tools.web_search=true", "--skip-git-repo-check", "-"),
}

#: Per-attempt ceiling (the macro collector's precedent); the fan-out budget
#: maths below only ever shrink it.
BACKEND_TIMEOUT_SECONDS = 1800.0
#: Share of the component budget reserved for pool reading, validation, and
#: the atomic writes around the backend calls.
FANOUT_HEADROOM_SECONDS = 120.0


def fanout_backend_timeout(n_jobs: int, concurrency: int, component_budget: float) -> float:
    """Per-job window for the fan-out's default runner.

    The window is split across concurrency waves, not speculative attempts:
    a validation retry shares its job's absolute deadline and consumes only
    the remainder. The aggregate fan-out deadline reserves headroom for
    summary handling and writes.
    """
    waves = max(1, math.ceil(n_jobs / max(1, concurrency)))
    share = (component_budget - FANOUT_HEADROOM_SECONDS) / waves
    return min(BACKEND_TIMEOUT_SECONDS, max(1.0, share))


#: Injectable subprocess boundary (tests fake this).
Runner = Callable[[str, str], str]  # (backend, prompt) -> brief text
#: The collector's own clock for ``generated_at`` (ticker contract
#: "Timestamp provenance"); tests inject a fixed one.
Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CollectorError(RuntimeError):
    """A collector failure whose message is the one-line stderr reason (R6)."""


class NoTickersError(CollectorError):
    """R1's distinct failure: even the core-yaml fallback yields no tickers."""


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TickerJob:
    """One ticker to collect, with the pool entry's investigation seed
    (``None``/``None`` for core tickers, which carry no nomination)."""

    ticker: str
    seed_catalyst_type: str | None = None
    seed_rationale: str | None = None


@dataclass
class TickerOutcome:
    ticker: str
    outcome: str  # "written" | "skipped" | "failed"
    reason: str | None = None
    sources_count: int | None = None
    catalyst_score: float | None = None
    attempts: int = 0
    path: Path | None = None


@dataclass
class CollectSummary:
    """Fan-out result; ``as_dict()`` is the R6 stdout JSON summary line."""

    date: date
    session: str
    outcomes: list[TickerOutcome] = field(default_factory=list)

    @property
    def requested(self) -> int:
        return len(self.outcomes)

    @property
    def written(self) -> int:
        return sum(1 for o in self.outcomes if o.outcome == "written")

    @property
    def skipped(self) -> int:
        return sum(1 for o in self.outcomes if o.outcome == "skipped")

    @property
    def failed(self) -> list[TickerOutcome]:
        return [o for o in self.outcomes if o.outcome == "failed"]

    def as_dict(self) -> dict:
        return {
            "date": self.date.isoformat(),
            "session": self.session,
            "requested": self.requested,
            "written": self.written,
            "skipped": self.skipped,
            "failed": [{"ticker": o.ticker, "reason": o.reason} for o in self.failed],
        }

    @property
    def success(self) -> bool:
        """R6: non-zero **only when every requested ticker failed**. A skip
        means the ticker's brief already exists on disk (R5), so a rerun mix
        of skipped + failed is partial success exactly like written + failed —
        the day's coverage is identical to the exit-0 run that wrote it."""
        return self.written >= 1 or self.skipped >= 1 or not self.failed


# ---------------------------------------------------------------------------
# Backend invocation (R3) — the default runner shells out; tests inject fakes
# ---------------------------------------------------------------------------


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def default_runner(
    backend: str,
    prompt: str,
    timeout: float = BACKEND_TIMEOUT_SECONDS,
    *,
    deadline: float | None = None,
) -> str:
    """Run the deep-search CLI for ``backend`` with the prompt on stdin.

    ``timeout`` is the per-job window ceiling; each call is also capped by
    the optional absolute deadline shared with that job's retry."""
    command = collect_command(backend, BACKEND_COMMANDS)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CollectorError(f"backend '{backend}' deadline exhausted before launch")
        timeout = min(timeout, remaining)
    try:
        proc = subprocess.run(
            command,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=call_env(command),
        )
    except FileNotFoundError as exc:
        raise CollectorError(f"backend CLI '{command[0]}' not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        collect_failed(backend, timeout_stdout(exc), component="ticker_collector")  # spend so far
        raise CollectorError(
            f"backend '{backend}' timed out after {int(timeout)}s"
        ) from exc
    if proc.returncode != 0:
        collect_failed(backend, proc.stdout, component="ticker_collector")
        reason = _first_line(proc.stderr or failure_stdout(backend, proc.stdout)) or "no output"
        raise CollectorError(f"backend '{backend}' exited {proc.returncode}: {reason}")
    try:
        return collect_output(backend, proc.stdout, component="ticker_collector")
    except EnvelopeError as exc:
        raise CollectorError(f"backend '{backend}' {exc}") from exc


# ---------------------------------------------------------------------------
# Prompt rendering (R2)
# ---------------------------------------------------------------------------

SEED_HEADER = (
    "Investigation seed from the pool builder's nomination — verify it "
    "independently with fresh searches; do not assume it still holds:"
)
NO_SEED_BLOCK = (
    "No investigation seed — this is a core holding; survey the name fresh "
    "with no prior hypothesis."
)


def render_seed_block(job: TickerJob) -> str:
    """The ``{{SEED}}`` block: the pool entry's catalyst_type/rationale as the
    investigation seed, or the explicit no-seed line for core tickers."""
    if job.seed_catalyst_type is None and job.seed_rationale is None:
        return NO_SEED_BLOCK
    lines = [SEED_HEADER]
    if job.seed_catalyst_type is not None:
        lines.append(f"- catalyst_type: {job.seed_catalyst_type}")
    if job.seed_rationale is not None:
        lines.append(f"- rationale: {job.seed_rationale}")
    return "\n".join(lines)


#: The original research protocol, kept byte-for-byte when no cap is set.
UNCAPPED_SEARCH_BUDGET = (
    "For each of the five sections below, run at least two\n"
    "distinct web searches with different angles before writing."
)


def render_search_budget(cap: int | None) -> str:
    """The ``{{SEARCH_BUDGET}}`` sentence (specs/llm-cost.md R10)."""
    if cap is None:
        return UNCAPPED_SEARCH_BUDGET
    return (
        f"Run at most {cap} web searches in total for this brief, at least one\n"
        "per section; spend the rest where fresh news matters most."
    )


def render_ticker_prompt(
    as_of: date,
    ticker: str,
    session: str,
    generator: str,
    seed_block: str,
    template_path: str | Path | None = None,
    max_searches: int | None = None,
    price_tape: str = price_tape_module.UNAVAILABLE,
    news_feed: str = "",
    tape_claim_format: bool = False,
) -> str:
    """Render the per-ticker deep-search prompt; any placeholder left
    unresolved raises (never send a partial render to the backend).
    ``tape_claim_format`` (subscription-exit, specs/price-tape.md P4) asks
    for tape figures in the one machine-checked form."""
    path = Path(template_path) if template_path is not None else TICKER_PROMPT_TEMPLATE
    text = path.read_text(encoding="utf-8")
    no_tape = price_tape == price_tape_module.UNAVAILABLE
    citation_rule = "" if no_tape else (
        " (a close or daily move taken from the Verified price tape cites "
        f"`{price_tape_module.TAPE_CITATION}`)")
    if tape_claim_format and not no_tape:
        citation_rule = (
            " (a close or daily move taken from the Verified price tape is written exactly as "
            f"`{price_tape_module.TAPE_CLAIM_FORMAT}` — the session's date, its close and "
            "optionally its change as the tape shows them; each is checked against the tape. "
            f"`{price_tape_module.TAPE_CITATION}` appears only right after such a claim — never "
            "on other commentary, trends or derived figures)")
    return render_template(
        text,
        {
            "DATE": as_of.isoformat(),
            "TICKER": ticker,
            "SESSION": session,
            "GENERATOR": generator,
            "SEED": seed_block,
            "SEARCH_BUDGET": render_search_budget(max_searches),
            "PRICE_TAPE": price_tape,
            # specs/us-news-feed.md: "" (off, non-us, empty) leaves the prompt unchanged.
            "NEWS_FEED": news_feed,
            # Only a writer that has a tape may cite it or take numbers from it
            # (specs/price-tape.md P2).
            "TAPE_CITATION_RULE": citation_rule,
            "TAPE_NUMBERS_RULE": "" if no_tape else (
                " or, for past closes and daily moves, the Verified price tape (do not search those)"),
        },
    )


# ---------------------------------------------------------------------------
# Pool reading + core-yaml fallback (R1)
# ---------------------------------------------------------------------------


def read_core_yaml(pool_dir: Path, session: str) -> list[str]:
    """Tickers from the user-maintained ``core.<session>.yaml``.

    Private reader (the contracts module exposes none): the contract's shape
    is a list of ``{ticker, note?}`` entries; bare-string entries are accepted
    too. A missing file is an empty core (pool-builder stage 1 behavior);
    a malformed file is a hard :class:`CollectorError`. Tickers whose symbol
    suffix derives the other session are skipped with a warning.
    """
    path = Path(pool_dir) / f"core.{session}.yaml"
    if not path.exists():
        logger.warning("%s missing — empty core layer", path)
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise CollectorError(f"core file {path} unreadable: {exc}") from exc
    if data is None:
        return []
    if not isinstance(data, list):
        raise CollectorError(f"core file {path} is not a YAML list of entries")
    tickers: list[str] = []
    for i, entry in enumerate(data):
        if isinstance(entry, str):
            ticker = entry.strip()
        elif isinstance(entry, dict) and isinstance(entry.get("ticker"), str):
            ticker = entry["ticker"].strip()
        else:
            raise CollectorError(
                f"core file {path} entry {i} has no 'ticker' — expected {{ticker, note?}}"
            )
        if not ticker:
            raise CollectorError(f"core file {path} entry {i} has an empty ticker")
        if session_for_ticker(ticker) != session:
            logger.warning(
                "core file %s: skipping '%s' — symbol suffix derives session '%s', not '%s'",
                path,
                ticker,
                session_for_ticker(ticker),
                session,
            )
            continue
        tickers.append(ticker)
    return tickers


def resolve_jobs(
    pool_dir: Path,
    session: str,
    as_of: date,
    pool_max_staleness_days: int,
    *,
    collect_core: bool = True,
) -> tuple[list[TickerJob], PoolReadResult]:
    """R1: the collection set is ``core ∪ opportunity`` per the pool
    contract's reading rule; an absent pool (no file, or gap beyond
    ``pool_max_staleness_days``) drops the opportunity layer and falls back to
    ``core.<session>.yaml`` so holdings never lose coverage.

    ``collect_core=False`` (specs/llm-cost.md R8: the session's core tickers
    are not analysed) leaves every core ticker out, the fallback included."""
    try:
        result = read_pool(pool_dir, session, as_of, pool_max_staleness_days)
    except ContractError as exc:
        raise CollectorError(f"pool file unreadable: {exc}") from exc

    jobs: list[TickerJob] = []
    seen: set[str] = set()

    def add(job: TickerJob) -> None:
        if job.ticker not in seen:
            seen.add(job.ticker)
            jobs.append(job)

    if result.staleness == "absent":
        if result.path is not None:
            logger.warning(
                "pool %s is %d days old (max %d) — treating the pool as absent; "
                "opportunity layer dropped, core coverage falls back to core.%s.yaml",
                result.path.name,
                result.gap_days,
                pool_max_staleness_days,
                session,
            )
        else:
            logger.warning(
                "no pool file for session '%s' dated on or before %s — "
                "falling back to core.%s.yaml",
                session,
                as_of.isoformat(),
                session,
            )
        if collect_core:
            for ticker in read_core_yaml(pool_dir, session):
                add(TickerJob(ticker))
        return jobs, result

    if result.staleness == "warn":
        logger.warning(
            "STALE POOL: serving %s for %s (%d day(s) old)",
            result.path.name if result.path else "?",
            as_of.isoformat(),
            result.gap_days or 0,
        )
    assert result.pool is not None  # fresh/warn always carry a parsed file
    if collect_core:
        for entry in result.pool.core:
            add(TickerJob(entry.ticker))
    for opp in result.pool.opportunity:
        add(TickerJob(opp.ticker, seed_catalyst_type=opp.catalyst_type,
                      seed_rationale=opp.rationale))
    return jobs, result


# ---------------------------------------------------------------------------
# Validation + single retry (R4)
# ---------------------------------------------------------------------------

RETRY_INSTRUCTIONS = (
    "# Previous attempt rejected by the structural validator\n"
    "\n"
    "Your previous brief failed validation with the errors listed below.\n"
    "Produce the complete corrected brief in the exact required format,\n"
    "fixing every error:\n"
)
#: Last in the retry prompt: the validator's own message shows the line as a
#: ``a|b|c`` pattern with a ``<rationale>`` slot, which must not be copied.
RETRY_FINAL_LINE = (
    "Check the last line before you answer. It must be one Impact line that\n"
    "starts with exactly one of these (without the backticks):\n"
    "\n"
    "- `**Impact**: bullish —`\n"
    "- `**Impact**: bearish —`\n"
    "- `**Impact**: neutral —`\n"
    "- `**Impact**: mixed —`\n"
    "\n"
    "and ends, on the same line, with one real sentence giving your reason. Use\n"
    "one direction only, never a `|` list or a `<...>` slot, and write nothing\n"
    "after that line.\n"
)


def build_retry_prompt(prompt: str, errors: list[str]) -> str:
    """R4 retry: the original prompt, the validator's full error list, then
    the exact final-line instruction."""
    bullets = "\n".join(f"- {error}" for error in errors)
    return f"{prompt}\n\n{RETRY_INSTRUCTIONS}\n{bullets}\n\n{RETRY_FINAL_LINE}"


_DIRECTIONS = "bullish|bearish|neutral|mixed"
#: The R4 formatting variants of an explicit final Impact line, as a whole
#: line: label bold or plain, ASCII or full-width colon, direction bold or
#: capitalized, a dash separator (a hyphen only with spaces around it, so
#: ``bullish-leaning`` is never read as ``bullish``).
_IMPACT_VARIANT_RE = re.compile(
    r"(?:\*\*Impact\*\*[:：]|\*\*Impact[:：]\*\*|Impact[:：])\s*"
    rf"(?P<bold>\*\*)?(?P<direction>(?i:{_DIRECTIONS}))(?(bold)\*\*)"
    r"(?:\s*[—–]\s*|\s+-\s+)(?P<rationale>[^\s—–-].*)"
)
#: R4's Impact-label line: before the word only whitespace, digits, punctuation
#: or symbols of the same line (any list marker, quote or emphasis), no letter.
_IMPACT_LABEL_LINE_RE = re.compile(
    r"^(?:[^\w\r\n]|[\d_])*impact[*_]*[ \t]*[:：]", re.IGNORECASE | re.MULTILINE
)
#: In a rationale: a second label, or a second direction given as a verdict.
_IMPACT_AMBIGUOUS_RE = re.compile(
    rf"\bimpact[*_]*\s*[:：]|^\W*(?:{_DIRECTIONS})\b|\b(?:{_DIRECTIONS})\b[*_]*\s*[—–:：|/]",
    re.IGNORECASE,
)
#: Right after a contract-form line's direction: a single ASCII hyphen without
#: whitespace on both sides joins a compound (``bullish-mixed``), which the
#: shared rule reads as ``bullish``. ``--`` is a dash.
_COMPOUND_DIRECTION_RE = re.compile(r"-(?!-)|\s+-(?![\s-])")
#: In a contract-form line's reason: an Impact label naming a direction, or a
#: direction that opens a clause and is all of it or takes its own separator
#: (``; bearish — …``). Narrower than the rewrite's guard above: prose such as
#: "the read is mixed: …" stays valid.
_SECOND_VERDICT_RE = re.compile(
    rf"\bimpact[*_]*\s*[:：][\s*_]*(?:{_DIRECTIONS})\b"
    r"|(?:^|[.;!?。；！？—–|]|--|\s-\s)[\s*_]*"
    rf"(?:{_DIRECTIONS})(?:[-/|](?:{_DIRECTIONS}))*[*_]*"
    r"(?:\s*(?:$|[.;!?。；！？—–:：|]|--)|\s+-\s)",
    re.IGNORECASE,
)
_PLACEHOLDER_RATIONALES = frozenset({
    "one-line rationale", "one line rationale", "one-sentence reason", "your one-sentence reason",
    "your reason", "rationale", "reason", "tbd", "todo", "n/a", "none",
})


def _is_placeholder(rationale: str) -> bool:
    bare = rationale.strip("<>[](){}*_`.… \t").lower()
    return (
        not any(char.isalpha() for char in bare)
        or bare in _PLACEHOLDER_RATIONALES
        or (rationale.startswith("<") and rationale.rstrip(". ").endswith(">"))
    )


def normalize_final_impact(text: str) -> str:
    """R4 pre-validation step: rewrite the last non-blank line to
    ``**Impact**: <direction> — <rationale>`` when it is an explicit Impact
    that differs only in formatting (``_IMPACT_VARIANT_RE``). Consumers match
    the contract's exact form, so a ``mixed`` left in a variant would go
    unread. Everything else — a line the validator accepts, no or several
    directions, a missing or placeholder rationale, another Impact label in
    the brief, text after the line — is returned unchanged for the validator.
    """
    kept = text.rstrip()
    lines = kept.splitlines()
    if not lines:
        return text
    last = lines[-1]
    if _IMPACT_RE.match(last.strip()):
        return text
    match = _IMPACT_VARIANT_RE.fullmatch(last.strip())
    if match is None or len(_IMPACT_LABEL_LINE_RE.findall(kept)) != 1:
        return text
    rationale = match["rationale"]
    if _IMPACT_AMBIGUOUS_RE.search(rationale) or _is_placeholder(rationale):
        return text
    logger.info("final Impact line rewritten to the contract's form (formatting only)")
    canonical = f"**Impact**: {match['direction'].lower()} — {rationale}"
    return f"{kept[: len(kept) - len(last)]}{canonical}{text[len(kept):]}"


def _prepare(raw: str) -> str:
    """The R4 pre-validation rewrites, applied to every attempt."""
    return normalize_final_impact(reconcile_sources_count(raw))


def _impact_errors(text: str) -> list[str]:
    """R4 checks the shared validator does not make: a contract-form final
    line with a compound direction, a second verdict or only a placeholder
    for a reason, and Impact-label lines that differ from each other (exact
    repeats are one read). The messages are fixed text: they reach the logs,
    so they never quote the brief."""
    lines = [line.strip() for line in split_frontmatter(text)[1].splitlines() if line.strip()]
    errors: list[str] = []
    final = _IMPACT_RE.match(lines[-1]) if lines else None
    if final:
        # The match ends on the reason's first character; "--" leaves a dash there.
        reason = lines[-1][final.end() - 1 :].lstrip("—–- ")
        if _COMPOUND_DIRECTION_RE.match(lines[-1][final.end(1) :]):
            errors.append(
                "the final Impact line joins its direction to another word with a hyphen "
                "— use exactly one direction, then a spaced em dash"
            )
        elif _SECOND_VERDICT_RE.search(reason):
            errors.append(
                "the final Impact line gives a second verdict — keep one direction "
                "and put any nuance in the reason's prose"
            )
        elif _is_placeholder(reason):
            errors.append(
                "the final Impact line has no real reason — replace the placeholder "
                "with one real sentence"
            )
    if len({line for line in lines if _IMPACT_LABEL_LINE_RE.match(line)}) > 1:
        errors.append(
            "brief has multiple different Impact lines — keep only one, as the last line"
        )
    return errors


def _validate(
    text: str, target: Path, generator: str, tape: str | None = None
) -> TickerBriefMeta:
    """Full collector-mode validation (R4): the ticker contract's hard
    requirements, the word-bound quality gate, the generator match, the
    collector's own Impact checks, and the filename/directory cross-check —
    all errors merged into one :class:`ContractError` so the retry prompt
    sees the complete list. ``tape`` (subscription-exit only) adds the
    deterministic tape-claim check (specs/price-tape.md P4)."""
    errors: list[str] = []
    meta: TickerBriefMeta | None = None
    try:
        meta, _body = parse_ticker_brief(text, expected_generator=generator)
    except ContractError as exc:
        errors.extend(exc.errors)
    errors.extend(_impact_errors(text))
    if tape is not None:
        errors.extend(price_tape_module.tape_claim_errors(split_frontmatter(text)[1], tape))
    if meta is not None:
        try:
            validate_ticker_brief_path(target, meta)
        except ContractError as exc:
            errors.extend(exc.errors)
    if errors or meta is None:
        raise ContractError(errors)
    return meta


def _accept(
    text: str, target: Path, generator: str, clock: Clock, tape: str | None
) -> tuple[str, TickerBriefMeta]:
    """Validate the model's brief, then — once it is accepted — stamp
    ``generated_at`` from the collector's clock (never the model's) and
    re-validate the stamped text. A stamp failure is a validation error."""
    _validate(text, target, generator, tape)
    stamped = stamp_generated_at(text, clock())
    return stamped, _validate(stamped, target, generator, tape)


def _generate_validated(
    runner: Runner,
    backend: str,
    prompt: str,
    target: Path,
    generator: str,
    clock: Clock | None = None,
    tape: str | None = None,
) -> tuple[str, TickerBriefMeta, int]:
    clock = clock or utc_now  # resolved per call (tests patch utc_now)
    text = _prepare(runner(backend, prompt))
    try:
        return (*_accept(text, target, generator, clock, tape), 1)
    except ContractError as first:
        logger.warning(
            "attempt 1 for %s failed validation (%d errors); retrying once",
            target,
            len(first.errors),
        )
        text = _prepare(runner(backend, build_retry_prompt(prompt, first.errors)))
        try:
            return (*_accept(text, target, generator, clock, tape), 2)
        except ContractError as second:
            raise CollectorError(
                "validation failed after retry: " + "; ".join(second.errors)
            ) from second


# ---------------------------------------------------------------------------
# Per-ticker collection (R3 isolation, R5 atomic + idempotent, R7 log)
# ---------------------------------------------------------------------------


def _displaced_generated_at(path: Path) -> str:
    """``generated_at`` of the revision about to be displaced, for the stable
    archive name; falls back to the file's mtime when unreadable."""
    try:
        data, _body, _errors = split_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        data = None
    if isinstance(data, dict):
        value = data.get("generated_at")
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return to_utc_iso(value)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return to_utc_iso(datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc))


def _log(log_path: Path, as_of: date, session: str, ticker: str, *fields: object) -> None:
    """R7: one ``date | session | ticker | sources_count | catalyst_score |
    outcome`` line. ``locked_append`` (not ``append_log_line``) because the
    fan-out writes from worker threads concurrently."""
    parts = (as_of.isoformat(), session, ticker, *fields)
    locked_append(log_path, LOG_FIELD_SEPARATOR.join(str(part) for part in parts))


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split()) or exc.__class__.__name__


def collect_one(
    job: TickerJob,
    *,
    as_of: date,
    session: str,
    backend: str,
    force: bool,
    runner: Runner,
    brief_dir: Path,
    log_path: Path,
    job_window: float | None = None,
    aggregate_deadline: float | None = None,
    max_searches: int | None = None,
    clock: Clock | None = None,
) -> TickerOutcome:
    """Collect one ticker's brief; never raises (R3: per-ticker isolation —
    any failure becomes a ``failed`` outcome in the summary). ``generated_at``
    is stamped from ``clock`` (default: the system UTC clock) once the
    model's brief is accepted."""
    target = brief_dir / job.ticker / f"{as_of.isoformat()}.md"
    try:
        refusal = subscription_exit_backend_error(backend)
        if refusal is not None:
            raise CollectorError(refusal)
        generator = collect_generator(backend, GENERATORS)
        #: specs/price-tape.md P4 — subscription-exit only: normal runs keep
        #: today's validation exactly.
        check_tape = subscription_exit_active()
        if target.exists() and not force:
            # R5: idempotent — this ticker's brief already exists for the date.
            logger.info("%s already exists — skipping (use --force to re-collect)", target)
            _log(log_path, as_of, session, job.ticker, "-", "-", "skipped")
            return TickerOutcome(job.ticker, "skipped", path=target)

        # Market data first: a slow read must not eat the backend's window.
        # P4: under subscription-exit the tape's own citation sentence is the
        # strict claim format too — the prompt never also asks for the loose one.
        price_tape = price_tape_module.render_tape(job.ticker, as_of, strict_claims=check_tape)
        logger.info("price tape for %s: newest %s, sha256 %s", job.ticker,
                    price_tape_module.newest_session(price_tape), price_tape_module.tape_digest(price_tape))
        news_feed = news_feed_module.render_feed(job.ticker, session, as_of)  # never raises
        if job_window is not None and aggregate_deadline is not None:
            job_deadline = min(aggregate_deadline, time.monotonic() + job_window)
            runner = functools.partial(
                runner, timeout=job_window, deadline=job_deadline
            )

        prompt = render_ticker_prompt(as_of, job.ticker, session, generator,
                                      render_seed_block(job),
                                      max_searches=max_searches,
                                      price_tape=price_tape, news_feed=news_feed,
                                      tape_claim_format=check_tape)
        text, meta, attempts = _generate_validated(
            runner, backend, prompt, target, generator, clock,
            price_tape if check_tape else None)

        if target.exists():  # only reachable with --force
            archived = archive_existing(target, _displaced_generated_at(target))
            if archived is not None:
                logger.info("archived previous revision to %s", archived)
        atomic_write(target, text)
        logger.info(
            "wrote %s (%d sources, catalyst_score %.1f, attempt %d)",
            target,
            meta.sources_count,
            meta.catalyst_score,
            attempts,
        )
        _log(
            log_path, as_of, session, job.ticker,
            meta.sources_count, meta.catalyst_score, "written",
        )
        return TickerOutcome(
            job.ticker,
            "written",
            sources_count=meta.sources_count,
            catalyst_score=meta.catalyst_score,
            attempts=attempts,
            path=target,
        )
    except Exception as exc:
        reason = _one_line(exc)
        logger.warning("collection failed for %s: %s", job.ticker, reason)
        _log(log_path, as_of, session, job.ticker, "-", "-", "failed")
        return TickerOutcome(job.ticker, "failed", reason=reason)


# ---------------------------------------------------------------------------
# Fan-out (R3)
# ---------------------------------------------------------------------------


def _resolve_concurrency(concurrency: int | None) -> int:
    if concurrency is None:
        raw = os.environ.get(CONCURRENCY_ENV, "").strip()
        concurrency = int(raw) if raw else DEFAULT_TICKER_COLLECT_CONCURRENCY
    if concurrency < 1:
        raise CollectorError(f"concurrency must be >= 1, got {concurrency}")
    return concurrency


def _subset_jobs(
    jobs: list[TickerJob], tickers: Iterable[str]
) -> tuple[list[TickerJob], list[TickerOutcome]]:
    """``--tickers`` filter: keep the requested subset in pool order; a
    requested ticker outside ``core ∪ opportunity`` is a per-ticker failure
    (the collector never invents pool membership)."""
    requested = [t.strip() for t in tickers if t.strip()]
    known = {job.ticker for job in jobs}
    selected = [job for job in jobs if job.ticker in requested]
    prefailed = [
        TickerOutcome(t, "failed", reason="not in pool (core ∪ opportunity) for this session")
        for t in dict.fromkeys(requested)  # de-duped, order preserved
        if t not in known
    ]
    return selected, prefailed


def collect_all(
    session: str,
    as_of: date | str | None = None,
    *,
    backend: str | None = None,
    force: bool = False,
    tickers: Sequence[str] | None = None,
    runner: Runner | None = None,
    brief_dir: str | Path | None = None,
    pool_dir: str | Path | None = None,
    concurrency: int | None = None,
    pool_max_staleness_days: int | None = None,
    funnel: FunnelEvents | None = None,
) -> CollectSummary:
    """Collect briefs for the session's ``core ∪ opportunity`` tickers.

    ``backend`` ``None`` resolves from the shared config's ``collect_backend``
    (env ``TRADINGAGENTS_COLLECT_BACKEND``, default ``claude`` per D20); an
    explicit value always wins. Raises :class:`NoTickersError` (R1's distinct
    failure) when even the core-yaml fallback yields no tickers, and
    :class:`CollectorError` on an unreadable pool/core file; individual ticker
    failures never raise — they are ``failed`` entries in the returned
    summary (R6).
    """
    if session not in SESSIONS:
        raise CollectorError(f"unknown session '{session}' — expected one of {sorted(SESSIONS)}")
    config = load_config()
    if backend is None:
        backend = config.collect_backend
    if backend not in GENERATORS:
        raise CollectorError(f"unknown backend '{backend}' — expected one of {sorted(GENERATORS)}")
    refusal = subscription_exit_backend_error(backend)
    if refusal is not None:
        raise CollectorError(refusal)
    if as_of is None:
        as_of = session_date(session)  # R1: today in the *session* timezone
    elif isinstance(as_of, str):
        as_of = date.fromisoformat(as_of)
    brief_dir = Path(brief_dir).expanduser() if brief_dir else config.ticker_brief_dir
    pool_dir = Path(pool_dir).expanduser() if pool_dir else config.pool_dir
    if pool_max_staleness_days is None:
        pool_max_staleness_days = config.pool_max_staleness_days
    max_workers = _resolve_concurrency(concurrency)
    log_path = brief_dir / COLLECTOR_LOG_NAME

    try:
        max_searches = collect_max_searches()
    except ValueError as exc:
        raise CollectorError(str(exc)) from None
    collect_core = session in core_analysis_sessions()
    jobs, pool_result = resolve_jobs(
        pool_dir, session, as_of, pool_max_staleness_days, collect_core=collect_core
    )
    prefailed: list[TickerOutcome] = []
    if tickers is not None:
        jobs, prefailed = _subset_jobs(jobs, tickers)
        for outcome in prefailed:
            logger.warning("requested ticker %s: %s", outcome.ticker, outcome.reason)
            _log(log_path, as_of, session, outcome.ticker, "-", "-", "failed")
    if not jobs and not prefailed and collect_core:
        raise NoTickersError(
            f"no tickers to collect for session '{session}' on {as_of.isoformat()} — "
            f"pool absent/empty and core.{session}.yaml yields none"
        )

    outcomes: list[TickerOutcome] = []
    if jobs:
        run = runner
        job_window: float | None = None
        aggregate_deadline: float | None = None
        if run is None:
            budget = float(config.component_timeouts.get("ticker_collectors", 2700))
            aggregate_deadline = time.monotonic() + budget - FANOUT_HEADROOM_SECONDS
            job_window = fanout_backend_timeout(len(jobs), max_workers, budget)
            run = default_runner
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(
                    collect_one,
                    job,
                    as_of=as_of,
                    session=session,
                    backend=backend,
                    force=force,
                    runner=run,
                    brief_dir=brief_dir,
                    log_path=log_path,
                    job_window=job_window,
                    aggregate_deadline=aggregate_deadline,
                    max_searches=max_searches,
                )
                for job in jobs
            ]
            outcomes = [future.result() for future in futures]  # collect_one never raises
    summary = CollectSummary(date=as_of, session=session, outcomes=outcomes + prefailed)
    _emit_collect_funnel(
        funnel or FunnelEvents(config.state_dir, session, as_of, "ticker_collectors"),
        summary,
        pool_result,
        subset=tickers is not None,
        core_off=not collect_core,
    )
    return summary


@best_effort
def _emit_collect_funnel(
    events: FunnelEvents,
    summary: CollectSummary,
    pool_result,
    *,
    subset: bool,
    core_off: bool = False,
) -> None:
    """Decision-funnel events (spec decision-funnel R1): one per collected
    ticker, plus the pool tickers collection never reaches on purpose.

    A core ticker is analysed every slot with or without its brief, so its
    failed collection is ``info`` (as a core eval ``fail`` is); only an
    opportunity ticker's failure excludes it."""
    pool = pool_result.pool
    if pool is None or pool_result.staleness == "absent":
        core = None  # only core tickers are collected without a usable pool
    else:
        core = {entry.ticker for entry in pool.core}
    for outcome in summary.outcomes:
        if outcome.outcome == "failed":
            is_core = core is None or outcome.ticker in core
            events.emit(
                "collect", outcome.ticker, "info" if is_core else "excluded", "failed",
                outcome.reason or "", attempts=outcome.attempts,
            )
        else:
            events.emit(
                "collect", outcome.ticker, "passed",
                "written" if outcome.outcome == "written" else "exists",
                outcome.reason or "",
                sources_count=outcome.sources_count, catalyst_score=outcome.catalyst_score,
            )
    if subset or pool is None:
        return  # a manual subset says nothing about the layers it skipped
    if core_off:
        for entry in pool.core:
            events.emit(
                "collect", entry.ticker, "excluded", "not-collected-core-off",
                "core not analysed in this session (catalyst-only) — no brief collected",
            )
    if pool_result.staleness == "absent":
        for entry in pool.opportunity:
            events.emit(
                "collect", entry.ticker, "excluded", "opportunity-dropped-stale-pool",
                f"pool {pool_result.gap_days} day(s) old — opportunity layer dropped",
                gap_days=pool_result.gap_days,
            )
        return
    for entry in pool.watch:
        events.emit(
            "collect", entry.ticker, "excluded", "not-collected-watch",
            "watch layer is not collected", score=entry.score,
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid date {value!r} — expected YYYY-MM-DD") from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline.ticker_collector",
        description="Collect per-ticker deep-search briefs for the session's pool "
        "(specs/ticker-brief-collector.md).",
    )
    parser.add_argument(
        "--session", required=True, choices=SESSIONS, help="session slot: cn | us"
    )
    parser.add_argument(
        "--date",
        type=_parse_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="as-of date in the session's local calendar "
        "(default: today in the session timezone; use for backfill)",
    )
    parser.add_argument(
        "--tickers",
        default=None,
        metavar="CSV",
        help="comma-separated subset of the pool's core ∪ opportunity tickers "
        "(manual runs; default: all)",
    )
    parser.add_argument(
        "--backend",
        choices=tuple(GENERATORS),
        default=None,
        help="deep-search backend (default: config collect_backend — claude per "
        "D20, env TRADINGAGENTS_COLLECT_BACKEND)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="re-collect tickers whose brief already exists for the date",
    )
    return parser


def main(argv: list[str] | None = None, runner: Runner | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    refusal = dotenv_only_refusal("ticker-collector")  # llm-subscription-exit E1
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    try:
        summary = collect_all(
            args.session,
            as_of=args.date,
            backend=args.backend,
            force=args.force,
            tickers=args.tickers.split(",") if args.tickers else None,
            runner=runner,
        )
    except KeyboardInterrupt:
        print("ticker-collector: interrupted", file=sys.stderr)
        return 130
    except NoTickersError as exc:
        # R1's distinct exit: not a crash, just nothing to do — but loudly so
        # the orchestrator can surface a broken pool/core configuration.
        print(f"ticker-collector: {_one_line(exc)}", file=sys.stderr)
        return 3
    except Exception as exc:  # unreadable pool/core, bad config — one-line reason
        logger.debug("collector failure detail", exc_info=True)
        print(f"ticker-collector: {_one_line(exc)}", file=sys.stderr)
        return 1
    # R6: stdout ends with exactly one JSON summary line.
    print(json.dumps(summary.as_dict(), ensure_ascii=False))
    if summary.success:
        return 0
    # Only reachable when written == skipped == 0 and failed == requested.
    print(
        f"ticker-collector: all {summary.requested} requested ticker(s) failed; "
        "none written",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())

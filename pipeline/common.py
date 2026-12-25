"""Dependency-light utilities shared by every pipeline component.

File-writing rules (atomic write, archive-before-replace, locked appends) come
from the data contracts in ``specs/``; session/timezone helpers implement the
design rule that slot dates always resolve in the *session* timezone, never the
host timezone (design doc D2 — the host may be America/Chicago).
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import importlib.util
import os
import re
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Atomic file operations
# ---------------------------------------------------------------------------


def atomic_write(path: str | Path, content: str, encoding: str = "utf-8") -> Path:
    """Write ``content`` to ``path`` atomically (temp file in the same
    directory + ``os.replace``). Killing the process mid-write can never leave
    a partial file at ``path``.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return path


def archive_existing(path: str | Path, generated_at: str | datetime) -> Path | None:
    """Move an existing file to ``<dir>/archive/<name-stem>.<generated_at><suffix>``.

    This is the contracts' archive-on-overwrite rule (e.g. a brief
    ``2026-08-03.us.md`` whose previous revision carried
    ``generated_at: 2026-08-03T12:35:00Z`` archives to
    ``archive/2026-08-03.us.2026-08-03T12:35:00Z.md``). ``generated_at`` is the
    frontmatter/JSON timestamp of the revision being displaced, so the archived
    name is stable and immutable — ledger hashes always resolve to preserved
    content. Archived revisions are never overwritten: ``generated_at`` is
    self-reported by the generator, so two displaced revisions can collide on
    the same name — the later one gets a ``.2``/``.3``/... disambiguator
    (``archive/2026-08-03.us.2026-08-03T12:35:00Z.2.md``) instead of silently
    destroying the earlier archive. Returns the archived path, or ``None``
    when ``path`` does not exist (nothing to archive).
    """
    path = Path(path)
    if not path.exists():
        return None
    if isinstance(generated_at, datetime):
        generated_at = to_utc_iso(generated_at)
    archive_dir = path.parent / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    target = archive_dir / f"{path.stem}.{generated_at}{path.suffix}"
    counter = 1
    while True:
        try:
            # Hardlink refuses to clobber an existing archived revision
            # (os.replace would), and a crash between link and unlink leaves
            # both copies — never zero.
            os.link(path, target)
            break
        except FileExistsError:
            counter += 1
            target = archive_dir / f"{path.stem}.{generated_at}.{counter}{path.suffix}"
        except FileNotFoundError:
            return None  # raced away since the exists() check — nothing to archive
    path.unlink(missing_ok=True)
    return target


def to_utc_iso(moment: datetime) -> str:
    """Render an aware datetime as the contracts' ISO 8601 UTC form (``...Z``)."""
    if moment.tzinfo is None:
        raise ValueError("naive datetime — contracts require timezone-aware UTC instants")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------


def sha256_text(text: str) -> str:
    """Hex sha256 of a string (UTF-8) — the ledger's brief/pool revision hash."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    """Hex sha256 of a file's bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Log / ledger appends
# ---------------------------------------------------------------------------

LOG_FIELD_SEPARATOR = " | "


def append_log_line(path: str | Path, *fields: object) -> None:
    """Append one ``field | field | ...`` line to a component log
    (collector R8 / evaluator R6 style). Creates parent directories.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = LOG_FIELD_SEPARATOR.join(str(field) for field in fields)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def locked_append(path: str | Path, line: str) -> None:
    """Append one line under an exclusive ``flock`` with ``O_APPEND``.

    The ledger contract requires jsonl writers to append atomically and the
    analysis runner to count-and-append run ids under an exclusive lock
    (single host), so concurrent slot and manual runs cannot interleave
    partial lines or mint duplicate ids.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not line.endswith("\n"):
        line += "\n"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Sessions (design doc D2: IANA names only; dates resolve in the session tz)
# ---------------------------------------------------------------------------

SESSION_TZ = {
    "cn": "Asia/Shanghai",
    "us": "America/New_York",
}

SESSIONS = tuple(SESSION_TZ)


def _session_zone(session: str) -> ZoneInfo:
    try:
        return ZoneInfo(SESSION_TZ[session])
    except KeyError:
        raise ValueError(
            f"unknown session {session!r} — expected one of {sorted(SESSION_TZ)}"
        ) from None


def session_now(session: str) -> datetime:
    """Current aware datetime in the session's timezone."""
    return datetime.now(tz=_session_zone(session))


def session_date(session: str, at: datetime | None = None) -> date:
    """The session-local calendar date at instant ``at`` (default: now).

    ``at`` must be timezone-aware; the host timezone never participates —
    e.g. 19:30 America/Chicago is already the *next* day for the ``cn``
    session (08:30 Asia/Shanghai).
    """
    zone = _session_zone(session)
    if at is None:
        at = datetime.now(timezone.utc)
    if at.tzinfo is None:
        raise ValueError("session_date requires an aware datetime (or None for now)")
    return at.astimezone(zone).date()


_CN_SUFFIXES = (".SS", ".SZ", ".HK")


def session_for_ticker(ticker: str) -> str:
    """Session a pipeline symbol belongs to: ``.SS``/``.SZ``/``.HK`` suffix
    means ``cn``, everything else ``us`` (ticker-brief contract's session
    uniqueness invariant).
    """
    return "cn" if ticker.upper().endswith(_CN_SUFFIXES) else "us"


@functools.cache
def market_calendar() -> ModuleType:
    """``tradingagents/dataflows/market_calendar.py`` (standard library only),
    loaded by its path: importing it through its package would run
    ``tradingagents/__init__`` — a dotenv load that changes ``os.environ``, and
    langchain — in the orchestrator and the web UI, which import neither."""
    path = Path(__file__).resolve().parent.parent / "tradingagents" / "dataflows" / "market_calendar.py"
    spec = importlib.util.spec_from_file_location("pipeline._market_calendar", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def closed_day(session: str, day: date) -> str | None:
    """Why ``session`` has no slot on ``day`` (its local date): a weekend, a
    regular NYSE holiday for ``us``, a holiday of both the mainland and the Hong
    Kong exchanges for ``cn``; None on a trading day (specs/orchestrator.md "US
    market holidays", "Mainland and Hong Kong holidays")."""
    if day.weekday() >= 5:
        return "a weekend"
    calendar = market_calendar()
    if session == "us" and not calendar.is_nyse_session(day):
        return "a NYSE holiday"
    if session == "cn" and not any(calendar.is_session(suffix, day) for suffix in _CN_SUFFIXES):
        return "a mainland and Hong Kong holiday"
    return None


def exchange_closed(ticker: str, day: date) -> bool:
    """Whether a slot on ``day`` leaves ``ticker`` out: its exchange has a
    holiday while another of its session's trades. False on a day without a
    slot, where a manual run keeps every name."""
    return closed_day(session_for_ticker(ticker), day) is None and not market_calendar().is_session(ticker, day)


def missing_holidays(session: str, day: date) -> str | None:
    """The slot summary's note when, a week after ``day``, the ``cn`` session is
    in a year whose holidays nobody has added yet (RUNBOOK.md §8), else None."""
    if session != "cn":
        return None
    year = (day + timedelta(days=7)).year
    missing = [suffix for suffix in _CN_SUFFIXES if market_calendar().holidays(suffix, year) is None]
    return f"no {year} holidays recorded for {'/'.join(missing)}" if missing else None


def slot_days(session: str, after: date, through: date, ticker: str | None = None) -> int:
    """How many days ``d`` with ``after < d <= through`` have a slot of
    ``session`` (:func:`closed_day`) — with ``ticker``, one that does not
    leave it out (:func:`exchange_closed`)."""
    days = (after + timedelta(days=k) for k in range(1, (through - after).days + 1))
    return sum(closed_day(session, d) is None and not (ticker and exchange_closed(ticker, d)) for d in days)


# ---------------------------------------------------------------------------
# Prompt templating
# ---------------------------------------------------------------------------


class TemplateError(ValueError):
    """A rendered template still contains ``{{...}}`` placeholders."""


_PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")


def render_template(text: str, mapping: dict[str, object]) -> str:
    """Substitute ``{{KEY}}`` placeholders and refuse partial renders.

    Any ``{{`` left in the output raises :class:`TemplateError` — a collector
    must never send a prompt with an unfilled ``{{SESSION}}`` to the backend.
    """
    out = text
    for key, value in mapping.items():
        out = out.replace("{{" + key + "}}", str(value))
    if "{{" in out:
        unresolved = sorted(set(_PLACEHOLDER_RE.findall(out)))
        detail = ", ".join(unresolved) if unresolved else "malformed '{{' sequence"
        raise TemplateError(f"unresolved template placeholders: {detail}")
    return out


def position_snapshot_stale(
    as_of: datetime, slot_date: date, next_session: date | None = None
) -> bool:
    """Contract: ``as_of`` older than 1 trading day ⇒ stale (ledger
    contract; the analysis runner's rule).

    A Friday refresh is still the most recent trading day's state on Monday
    (only weekend days in between); a whole trading session between ``as_of``
    and the slot means that session's refresh was missed.

    ``next_session`` is the snapshot's broker-calendar session after
    ``as_of`` (ledger contract): stale iff that session is earlier than the
    slot. Without it, sessions are approximated as weekdays — a holiday then
    reads as a missed refresh, which degrades to position state UNKNOWN,
    never to stale numbers.
    """
    as_of_day = as_of.astimezone(timezone.utc).date()
    if as_of_day >= slot_date:
        return False
    if next_session is not None:
        return next_session < slot_date
    between = sum(1 for offset in range(1, max(0, (slot_date - as_of_day).days))
                  if (as_of_day + timedelta(days=offset)).weekday() < 5)
    return between >= 1

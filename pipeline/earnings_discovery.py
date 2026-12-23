"""US earnings discovery, research only — specs/earnings-discovery.md.

A deterministic candidate pool beside the trading pool: upcoming-earnings leads
(yfinance calendar), confirmed 8-K item 2.02 filings (SEC full-text search) and
company mentions in the macro briefs, with price follow-up of the disclosures.
No model call, no order, nothing the trading path reads; its only output
outside its own directory is a few lines in the US research digest.

Every external read is bounded and fails into the day's coverage record.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import logging
import os
import re
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from pipeline import news_feed
from pipeline.common import atomic_write, sha256_text, to_utc_iso

logger = logging.getLogger("pipeline.earnings_discovery")

ENABLE_ENV = "TRADINGAGENTS_US_EARNINGS_DISCOVERY"
NEW_YORK = ZoneInfo("America/New_York")
SUBDIR = "earnings_discovery"

CALENDAR_DAYS = 7
CALENDAR_PAGE = 100
CALENDAR_MAX_PAGES = 20
CALENDAR_BUDGET_S = 20.0

SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
FILING_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/{accession}-index.htm"
SEC_PAGE = 100
SEC_MAX_PAGES_PER_DAY = 40
SEC_BUDGET_S = 35.0
#: The read budgets sum to less than the orchestrator's 120 s wait.
COMPANIES_BUDGET_S = 10.0
ACCEPT_BUDGET_S = 15.0
ACCEPT_MAX_REQUESTS = 40
ACCEPT_MAX_FAILURES = 2
SESSION_OPEN = dtime(9, 30)
FALLBACK_BASIS = "file-date-fallback"
#: A filing this recent goes first (four days covers a weekend).
FRESH_DAYS = 4
#: Above this share of names without bars, the price read says so.
MISSING_SHARE = 0.1
#: Days re-read every run, and how far back an incomplete day is retried.
SEC_OVERLAP_DAYS = 4
SEC_LOOKBACK_DAYS = 7
COMPANIES_CACHE_DAYS = 7

BRIEF_DAYS = 3
PRICE_BUDGET_S = 30.0
PRICE_HISTORY_DAYS = 45
CHECKPOINTS = (1, 3, 5, 10)
LIQUIDITY_USD = 20_000_000
VOLUME_MULTIPLE = 2.0
LEAD_OVER_SPY = 0.05
PRIOR_SESSIONS = 20
RETENTION_DAYS = 35
#: A disclosure this recent is listed in the digest (D10 is about 14 days).
ACTIVE_DAYS = 16
DIGEST_NAMES = 8
DIGEST_FOLLOWED = 4
DIGEST_HOLES = 6
DIGEST_LINE_CHARS = 220
DIGEST_MAX_LINES = 8

_SYMBOL_RE = re.compile(r"[A-Z]{1,5}(?:-[A-Z])?")
_ACCESSION_RE = re.compile(r"\d{10}-\d{2}-\d{6}")
_INSTANT_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")  # as to_utc_iso writes it
_DISPLAY_TICKERS_RE = re.compile(r"\(([A-Z0-9.\-]+(?:,\s*[A-Z0-9.\-]+)*)\)\s+\(CIK ")


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """E3: a declared SEC agent and no off switch."""
    env = os.environ if env is None else env
    if (env.get(ENABLE_ENV) or "").strip().lower() in ("off", "0", "false", "no"):
        return False
    return bool((env.get(news_feed.SEC_USER_AGENT_ENV) or "").strip())


def root_dir(state_dir: str | Path) -> Path:
    return Path(state_dir) / SUBDIR


def _bounded(call: Callable, seconds: float):
    """``call()`` on a daemon thread, abandoned after ``seconds``."""
    box: dict = {}

    def run() -> None:
        try:
            box["value"] = call()
        except Exception as exc:
            box["error"] = exc

    worker = threading.Thread(target=run, name="earnings-discovery-read", daemon=True)
    worker.start()
    worker.join(max(0.0, seconds))
    if worker.is_alive():
        raise TimeoutError("read abandoned")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _active_since(slot_date: date) -> str:
    return (slot_date - timedelta(days=ACTIVE_DAYS)).isoformat()


def _retained_since(slot_date: date) -> str:
    return (slot_date - timedelta(days=RETENTION_DAYS)).isoformat()


def _fresh_since(slot_date: date) -> str:
    return (slot_date - timedelta(days=FRESH_DAYS)).isoformat()


def _dump(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def _clean(text: object, limit: int = 120) -> str:
    line = " ".join(re.sub(r"[\x00-\x1f\x7f<>{}]+", " ", str(text or "")).split())
    return line[:limit]


# ---------------------------------------------------------------------------
# SEC companies and symbol mapping
# ---------------------------------------------------------------------------


@dataclass
class Companies:
    """SEC's ticker file: cik -> (name, tickers in SEC order)."""

    by_cik: dict[int, tuple[str, list[str]]]

    def __post_init__(self) -> None:
        self.by_symbol = {t: cik for cik, (_n, tickers) in self.by_cik.items() for t in tickers}

    def primary(self, cik: int, shown: set[str] | None = None) -> str | None:
        """The issuer's first plain US listing (of those ``shown``)."""
        for ticker in self.by_cik.get(cik, ("", []))[1]:
            if plain_us_symbol(ticker) and (not shown or ticker in shown):
                return ticker
        return None


def plain_us_symbol(symbol: str) -> bool:
    """Common-stock shape: not an OTC foreign listing, warrant, right, unit or
    preferred."""
    return bool(_SYMBOL_RE.fullmatch(symbol)) and not (len(symbol) == 5 and symbol[-1] in "FYWRU")


def load_companies(root: Path, user_agent: str, now: datetime, get: news_feed.SecGet) -> Companies:
    """``company_tickers.json``, cached; a failed refresh keeps the stale copy
    (no copy at all raises)."""
    path = root / "sec_companies.json"
    cached = None
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
        data = _read_json(path)
        fetched = datetime.fromisoformat(data["fetched_at"].replace("Z", "+00:00"))
        cached = (Companies({int(k): (str(n), list(t)) for k, (n, t) in data["companies"].items()}), fetched)
    if cached and now - cached[1] < timedelta(days=COMPANIES_CACHE_DAYS):
        return cached[0]
    try:
        raw = get(news_feed.COMPANY_TICKERS_URL, user_agent)
        by_cik: dict[int, tuple[str, list[str]]] = {}
        for row in raw.values():
            cik, ticker = int(row["cik_str"]), str(row["ticker"]).upper()
            by_cik.setdefault(cik, (_clean(row.get("title")), []))[1].append(ticker)
        if not by_cik:
            raise ValueError("empty company_tickers.json")
    except Exception as exc:
        if cached is None:
            raise
        logger.warning("earnings discovery: SEC ticker refresh failed (%s) — stale copy", type(exc).__name__)
        return cached[0]
    atomic_write(path, _dump({"fetched_at": to_utc_iso(now),
                              "companies": {str(k): [n, t] for k, (n, t) in by_cik.items()}}))
    return Companies(by_cik)


# ---------------------------------------------------------------------------
# Calendar leads
# ---------------------------------------------------------------------------


def _calendar_page(start: date, end: date, offset: int):
    """The network seam for the yfinance calendar (tests replace it)."""
    from yfinance import Calendars

    return Calendars().get_earnings_calendar(
        filter_most_active=False, start=start.isoformat(), end=end.isoformat(),
        limit=CALENDAR_PAGE, offset=offset, force=True)


def _rows(frame) -> list[dict]:
    rows = []
    for symbol, row in frame.iterrows():
        symbol = row.get("Symbol", symbol)
        when = row.get("Event Start Date")
        if when is None or when != when:  # NaT
            continue
        if getattr(when, "tzinfo", None) is not None:
            when = when.astimezone(NEW_YORK)
        timing = str(row.get("Timing") or "").upper()
        rows.append({"symbol": str(symbol).strip().upper(),
                     "name": _clean(row.get("Company Name") or row.get("Company")),
                     "date": str(when)[:10], "timing": timing if timing in ("BMO", "AMC") else None})
    return rows


def fetch_calendar(slot_date: date) -> tuple[list[dict], dict]:
    """``(leads, coverage)`` for the slot date and CALENDAR_DAYS after it. The
    end bound is one day later: the query compares instants."""
    end = slot_date + timedelta(days=CALENDAR_DAYS + 1)
    deadline = time.monotonic() + CALENDAR_BUDGET_S
    leads: list[dict] = []
    status, note = "partial", "page cap"
    for page in range(CALENDAR_MAX_PAGES):
        try:
            frame = _bounded(lambda page=page: _calendar_page(slot_date, end, page * CALENDAR_PAGE),
                             deadline - time.monotonic())
            rows, size = _rows(frame), len(frame)
        except Exception as exc:
            status, note = ("partial" if leads else "failed"), type(exc).__name__
            break
        leads += rows
        if size < CALENDAR_PAGE:
            status, note = ("ok" if leads else "empty"), ""
            break
    return leads, {"status": status, "note": note, "rows": len(leads)}


# ---------------------------------------------------------------------------
# SEC disclosures
# ---------------------------------------------------------------------------


def _sec_days(slot_date: date, done: Mapping[str, bool]) -> list[date]:
    """Weekdays to read, newest first: the overlap window, and older days (to
    the lookback) that an earlier run did not read completely or, having run
    before them, never saw. A first run goes back only the overlap."""
    days = []
    for back in range(SEC_LOOKBACK_DAYS + 1):
        day = slot_date - timedelta(days=back)
        key = day.isoformat()
        missed = done.get(key) is False or (bool(done) and key not in done and key > min(done))
        if day.weekday() < 5 and (back <= SEC_OVERLAP_DAYS or missed):
            days.append(day)
    return days


def _unseen_days(slot_date: date, done: Mapping[str, bool]) -> list[str]:
    """Weekdays since the last recorded one that already left the lookback (the
    host was off): they will not be read."""
    if not done:
        return []
    day, oldest = date.fromisoformat(max(done)), slot_date - timedelta(days=SEC_LOOKBACK_DAYS)
    out = []
    while (day := day + timedelta(days=1)) < oldest:
        if day.weekday() < 5:
            out.append(day.isoformat())
    return out[-20:]


def _fetch_day(day: date, user_agent: str, get: news_feed.SecGet, deadline: float,
               hits: dict[str, dict]) -> bool:
    """Add the day's filings to ``hits`` (by accession); True when all read."""
    offset = 0
    for _page in range(SEC_MAX_PAGES_PER_DAY):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        url = SEARCH_URL + "?" + urlencode({"forms": "8-K", "dateRange": "custom", "startdt": day.isoformat(),
                                            "enddt": day.isoformat(), "from": offset, "size": SEC_PAGE})
        data = _bounded(lambda url=url: get(url, user_agent), remaining)
        total = data["hits"]["total"]
        rows = data["hits"]["hits"]
        for row in rows:
            source = row.get("_source") if isinstance(row, dict) else None
            if isinstance(source, dict) and _ACCESSION_RE.fullmatch(str(source.get("adsh"))):
                hits[source["adsh"]] = source
        offset += len(rows)
        if offset >= int(total["value"]) and total.get("relation", "eq") == "eq":
            return True
        if not rows:
            return False
    return False


def fetch_disclosures(slot_date: date, user_agent: str, companies: Companies, done: dict[str, bool],
                      get: news_feed.SecGet) -> tuple[list[dict], dict[int, str], dict]:
    """``(item 2.02 disclosures, cik -> SIC, coverage)``; updates ``done``."""
    deadline = time.monotonic() + SEC_BUDGET_S
    hits: dict[str, dict] = {}
    incomplete: list[str] = []
    errors = read = 0
    unseen = _unseen_days(slot_date, done)
    for day in _sec_days(slot_date, done):
        try:
            complete = errors < 2 and _fetch_day(day, user_agent, get, deadline, hits)
        except Exception as exc:
            logger.warning("earnings discovery: SEC search for %s failed (%s)", day, type(exc).__name__)
            errors += 1
            complete = False
        else:
            errors = 0 if complete else errors
        key = day.isoformat()
        read += complete
        # Only a read made after the filing date ended is final; today's is
        # provisional: owed again, and not by itself a hole.
        done[key] = done.get(key, False) or (complete and day < slot_date)
        if not complete:
            incomplete.append(key + (" (re-read)" if done[key] else ""))
    for key in unseen:
        done.setdefault(key, False)
    # A day that left the lookback without a final read is a gap, reported for
    # as long as its filings would still be listed.
    oldest = (slot_date - timedelta(days=SEC_LOOKBACK_DAYS)).isoformat()
    gaps = sorted(day for day, final in done.items() if not final and day < oldest)
    for day in [day for day, final in done.items() if day < (oldest if final else _active_since(slot_date))]:
        del done[day]

    disclosures, sics, rejected = [], {}, {}
    for accession, source in hits.items():
        try:
            ciks = [int(c) for c in source.get("ciks") or []]
            codes = [str(s) for s in source.get("sics") or [] if str(s).isdigit()]
            if len(ciks) == 1 and codes:
                sics[ciks[0]] = codes[0]
            if source.get("form") != "8-K" or "2.02" not in (source.get("items") or []):
                continue
            filed = date.fromisoformat(str(source["file_date"]))
            if filed > slot_date:
                continue
            shown = {t.strip() for name in source.get("display_names") or []
                     for group in _DISPLAY_TICKERS_RE.findall(str(name)) for t in group.split(",")}
            symbols = {companies.primary(cik, shown) for cik in ciks} - {None}
        except (KeyError, TypeError, ValueError):
            rejected["malformed"] = rejected.get("malformed", 0) + 1
            continue
        if len(symbols) != 1:
            reason = "ambiguous" if symbols else "unmapped"
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        symbol = symbols.pop()
        cik = companies.by_symbol[symbol]
        disclosures.append({"symbol": symbol, "adsh": accession, "file_date": filed.isoformat(),
                            "url": FILING_URL.format(cik=cik, folder=accession.replace("-", ""),
                                                     accession=accession)})
    status = "ok" if not incomplete and not gaps else ("partial" if read or hits else "failed")
    coverage = {"status": status, "incomplete_dates": sorted(incomplete), "gap_dates": gaps,
                "provisional_date": slot_date.isoformat() if done.get(slot_date.isoformat()) is False else None,
                "filings": len(hits), "disclosures": len(disclosures), "rejected": rejected}
    return disclosures, sics, coverage


# ---------------------------------------------------------------------------
# Brief mentions
# ---------------------------------------------------------------------------

_SUFFIXES = {"inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "plc", "llc", "lp",
             "holdings", "holding", "group", "sa", "nv", "ag", "se", "the", "&", "and"}
# "s&p": a brief's "S&P Global" is nearly always the publisher of a PMI or a
# rating, not the company; SPGI still matches by cashtag or exchange tag.
_GENERIC = {"s&p", "global", "industrial", "national", "american", "united", "states", "energy", "capital", "financial",
            "first", "new", "technology", "technologies", "resources", "international", "general", "growth",
            "value", "income", "trust", "fund", "gold", "oil", "gas", "power", "digital", "data", "core", "main",
            "street", "central", "bank", "services", "solutions", "systems", "bancorp", "market", "markets",
            "economy", "consumer", "manufacturing", "of", "and", "&", "us", "china", "credit", "trade"}
ALIASES = {"Nvidia": "NVDA", "NVIDIA": "NVDA", "Micron": "MU", "Apple": "AAPL", "Broadcom": "AVGO",
           "Oracle": "ORCL", "Tesla": "TSLA", "Netflix": "NFLX", "Palantir": "PLTR", "Salesforce": "CRM",
           "Adobe": "ADBE", "Amazon": "AMZN", "Microsoft": "MSFT", "Alphabet": "GOOGL", "Google": "GOOGL",
           "Intel": "INTC", "Qualcomm": "QCOM", "FedEx": "FDX", "Nike": "NKE", "Costco": "COST"}
_URL_TEXT_RE = re.compile(r"https?://[^\s)\]>]+")
_CASHTAG_RE = re.compile(r"(?<![\w$])\$([A-Z]{2,5})\b")
_EXCHANGE_RE = re.compile(r"\((?:NASDAQ|Nasdaq|NYSE)\s*:\s*([A-Z]{1,5})\)")


def _name_words(title: str) -> list[str]:
    words = re.sub(r"/[A-Za-z]{2,}/?|\\[A-Za-z]+\\?|[.,]", " ", title).split()
    while words and words[-1].lower() in _SUFFIXES:
        words.pop()
    while words and words[0].lower() == "the":
        words.pop(0)
    return words


def _name_index(companies: Companies) -> dict[str, tuple[list[str], str]]:
    """lower-case name -> (words, symbol); a name two issuers share is dropped."""
    found: dict[str, tuple[list[str], str]] = {}
    shared: set[str] = set()
    for cik, (title, _tickers) in companies.by_cik.items():
        symbol = companies.primary(cik)
        words = _name_words(title)
        if symbol is None or not words:
            continue
        if len(words) == 1:
            if len(words[0]) < 5 or not re.search(r"[a-z][A-Z]", words[0]):
                continue
        elif all(w.lower() in _GENERIC for w in words):
            continue
        key = " ".join(words).lower()
        if key in found and found[key][1] != symbol:
            shared.add(key)
        found[key] = (words, symbol)
    return {key: value for key, value in found.items() if key not in shared}


def find_mentions(text: str, companies: Companies, index: dict | None = None) -> dict[str, str]:
    """symbol -> what matched (a name or tag from the text's own vocabulary)."""
    index = _name_index(companies) if index is None else index
    text = _URL_TEXT_RE.sub(" ", text)
    lowered = text.lower()
    found: dict[str, str] = {}
    for symbol in [*_CASHTAG_RE.findall(text), *_EXCHANGE_RE.findall(text)]:
        if symbol in companies.by_symbol and plain_us_symbol(symbol):
            found.setdefault(symbol, symbol)
    for alias, symbol in ALIASES.items():
        if symbol in companies.by_symbol and re.search(rf"(?<![\w-]){alias}(?![\w-])", text):
            found.setdefault(symbol, alias)
    for words, symbol in index.values():
        if words[0].lower() not in lowered:
            continue
        pattern = r"(?<![\w-])" + r"\s+".join(map(re.escape, words)) + r"(?![\w-])"
        for match in re.finditer(pattern, text, 0 if len(words) == 1 else re.IGNORECASE):
            written = match.group(0).split()
            if all(w[0].isupper() or w[0].isdigit() or w.lower() in ("and", "of", "&") for w in written):
                found.setdefault(symbol, " ".join(words))
                break
    return found


def read_mentions(brief_dir: Path, slot_date: date, companies: Companies) -> tuple[list[dict], dict]:
    index = _name_index(companies)
    mentions, briefs, failed = [], 0, 0
    for back in range(BRIEF_DAYS + 1):
        for session in ("cn", "us"):
            path = brief_dir / f"{(slot_date - timedelta(days=back)).isoformat()}.{session}.md"
            if not path.exists():
                continue
            try:
                text = path.read_text(encoding="utf-8")
                found = find_mentions(text, companies, index)
            except (OSError, UnicodeDecodeError) as exc:
                logger.warning("earnings discovery: brief %s unreadable (%s)", path.name, type(exc).__name__)
                failed += 1
                continue
            briefs += 1
            digest = sha256_text(text)
            mentions += [{"symbol": s, "brief": path.name, "sha256": digest, "matched": m}
                         for s, m in sorted(found.items())]
    status = "failed" if failed and not briefs else ("partial" if failed else ("ok" if briefs else "empty"))
    return mentions, {"status": status, "briefs": briefs, "mentions": len({m["symbol"] for m in mentions})}


# ---------------------------------------------------------------------------
# Prices and follow-up
# ---------------------------------------------------------------------------


def finished_bars(frame, now: datetime) -> dict[str, tuple[float, float]]:
    """date -> (close, volume) of finished New York sessions only."""
    local = now.astimezone(NEW_YORK)
    today = local.date().isoformat()
    closed = local.time() >= dtime(16, 30)
    bars = {}
    for day, close, volume in zip(frame["Date"], frame["Close"], frame["Volume"], strict=True):
        day = str(day)[:10]
        if (day < today or (day == today and closed)) and close > 0 and volume >= 0:
            bars[day] = (float(close), float(volume))
    return bars


def _prior(bars: dict, sessions: list[str], end: int) -> tuple[float, float] | None:
    """(mean dollar volume, mean volume) of the 20 sessions before index
    ``end``; None unless every one has a bar."""
    window = sessions[max(0, end - PRIOR_SESSIONS):end]
    if len(window) < PRIOR_SESSIONS or any(day not in bars for day in window):
        return None
    return (sum(bars[d][0] * bars[d][1] for d in window) / PRIOR_SESSIONS,
            sum(bars[d][1] for d in window) / PRIOR_SESSIONS)


def _excess(bars: dict, spy: dict, start: str, end: str) -> float:
    return (bars[end][0] / bars[start][0] - 1) - (spy[end][0] / spy[start][0] - 1)


def _have(bars: dict, spy: dict, *days: str) -> bool:
    return all(day in bars and day in spy for day in days)


def _reaction(bars: dict, spy: dict, sessions: list[str], index: int) -> dict | None:
    """The reaction-day measures for session ``index``; None when a bar is
    missing."""
    prior = _prior(bars, sessions, index)
    if prior is None or index < 1 or prior[1] <= 0 or not _have(bars, spy, sessions[index - 1], sessions[index]):
        return None
    dollar, volume = prior
    ratio = bars[sessions[index]][1] / volume
    lead = _excess(bars, spy, sessions[index - 1], sessions[index])
    liquid = dollar >= LIQUIDITY_USD
    return {"d1": sessions[index], "avg_dollar_volume": round(dollar), "liquid": liquid,
            "volume_ratio": round(ratio, 2), "lead_vs_spy": round(lead, 4),
            "breakout": liquid and ratio >= VOLUME_MULTIPLE and lead >= LEAD_OVER_SPY}


def _calendar_release(file_date: str, leads: Mapping[str, dict]) -> tuple[date, str] | None:
    """(first day D1 may be, basis) from a calendar lead's timing on the filing
    date or the day before."""
    filed = date.fromisoformat(file_date)
    for day in (filed, filed - timedelta(days=1)):
        timing = (leads.get(day.isoformat()) or {}).get("timing")
        if timing:
            return (day if timing == "BMO" else day + timedelta(days=1)), f"calendar-{timing.lower()}"
    return None


def _acceptance_release(accepted_at: datetime) -> date:
    """First day whose 09:30 New York open comes after EDGAR accepted."""
    if accepted_at.tzinfo is None:
        raise ValueError("acceptance time needs a time zone")
    local = accepted_at.astimezone(NEW_YORK)
    return local.date() if local.time() < SESSION_OPEN else local.date() + timedelta(days=1)


def _release(disclosure: dict, leads: Mapping[str, dict], accepted_at: datetime | None) -> tuple[date, str]:
    """(first day D1 may be, basis), from release-time evidence only — never
    from price or volume."""
    calendar = _calendar_release(disclosure["file_date"], leads)
    if accepted_at is None and disclosure.get("accepted_at"):
        accepted_at = datetime.fromisoformat(disclosure["accepted_at"].replace("Z", "+00:00"))
    if accepted_at is not None:
        accepted = _acceptance_release(accepted_at)
        # A filing cannot be accepted before its release was public.
        if calendar is None or calendar[0] > accepted:
            return accepted, "acceptance"
    if calendar is not None:
        return calendar
    return date.fromisoformat(disclosure["file_date"]) + timedelta(days=1), FALLBACK_BASIS


def _evidenced(basis: str | None) -> bool:
    return basis == "acceptance" or str(basis).startswith("calendar-")


def follow_up(disclosure: dict, leads: Mapping[str, dict], bars: dict, spy: dict,
              accepted_at: datetime | None = None, sessions: list[str] | None = None) -> dict:
    """The disclosure's follow-up record, extended from what was recorded
    before: a computed checkpoint is never erased, and D1 moves only on better
    release-time evidence (the earlier record is kept under ``revised_from``).

    ``accepted_at`` (tz-aware) overrides the disclosure's own, for replays.
    ``sessions`` is the session calendar; by default every date SPY or the
    stock has a bar, so a bar SPY lacks is missing rather than a holiday."""
    record = dict(disclosure.get("followup") or {})
    sessions = sorted(set(spy) | set(bars)) if sessions is None else sessions
    first, basis = _release(disclosure, leads, accepted_at)
    index = next((i for i, s in enumerate(sessions) if s >= first.isoformat()), None)
    better = "d1" in record and _evidenced(basis) and (
        not _evidenced(record.get("basis"))
        # acceptance shows the news was out before the recorded D1 opened
        or (basis == "acceptance" and index is not None and sessions[index] < record["d1"]))
    if "d1" not in record or better:
        chosen = None if index is None else _reaction(bars, spy, sessions, index)
        if chosen is not None:
            fresh = {**chosen, "basis": basis}
            if better:
                fresh["revised_from"] = {k: record.get(k) for k in ("d1", "basis", "checkpoints")}
            record = fresh
        elif "d1" not in record:
            return {**record, "status": "pending" if index is None else "no-data"}
    checkpoints = dict(record.get("checkpoints") or {})
    start = sessions.index(record["d1"]) if record["d1"] in sessions else None
    for n in CHECKPOINTS:
        key = f"D{n}"
        if start is None or start < 1 or isinstance(checkpoints.get(key), float):
            continue
        if start + n - 1 >= len(sessions):
            checkpoints[key] = "pending"
            continue
        before, last = sessions[start - 1], sessions[start + n - 1]
        checkpoints[key] = round(_excess(bars, spy, before, last), 4) if _have(bars, spy, before, last) else "missing"
    record["checkpoints"] = checkpoints
    base = checkpoints.get("D1")
    record["reversal"] = bool(record.get("reversal")) or (isinstance(base, float) and any(
        isinstance(v, float) and v * base < 0 for k, v in checkpoints.items() if k != "D1"))
    record["status"] = "done" if isinstance(checkpoints.get("D10"), float) else "following"
    return record


def _unsettled(disclosure: dict, since: str) -> bool:
    """Not yet followed to D10, or recent and still on a fallback day that
    evidence may replace."""
    record = disclosure.get("followup") or {}
    return record.get("status") != "done" or (
        disclosure["file_date"] >= since and not _evidenced(record.get("basis")))


def read_prices(pool: dict, slot_date: date, now: datetime) -> tuple[dict, dict, dict]:
    """``(spy bars, symbol -> bars, coverage)``; updates each priced row's
    liquidity. A failed read returns no bars and leaves the pool as it was."""
    from tradingagents.dataflows.alpaca_bars import fetch_daily_bars_batch

    def rank(item: tuple[str, dict]) -> tuple:
        symbol, row = item
        upcoming = min((d for d in row["leads"] if d >= slot_date.isoformat()), default="9999")
        newest = max((d["file_date"] for d in row["disclosures"]), default="")
        return (not row["disclosures"], newest < _fresh_since(slot_date), not row["mentions"], upcoming, symbol)

    since, retained = _active_since(slot_date), _retained_since(slot_date)
    # An entry past retention is only awaiting its archive: it is not followed.
    live = {symbol: [d for d in row["disclosures"] if d["file_date"] >= retained] for symbol, row in pool.items()}
    wanted = [symbol for symbol, row in sorted(pool.items(), key=rank)
              if any(_unsettled(d, since) for d in live[symbol])
              or (not live[symbol] and (row["leads"] or row["mentions"]))]
    if not wanted:
        return {}, {}, {"status": "ok", "requested": 0, "priced": 0}
    # A settled record keeps its values without bars, so it never widens the read.
    filed = [date.fromisoformat(d["file_date"]) for symbol in wanted for d in live[symbol]
             if _unsettled(d, since)]
    start = datetime.combine(min([slot_date, *filed]) - timedelta(days=PRICE_HISTORY_DAYS), dtime(0),
                             tzinfo=timezone.utc)
    try:
        frames, unread = fetch_daily_bars_batch(["SPY", *wanted], start, now=now, budget_s=PRICE_BUDGET_S)
        spy = finished_bars(frames["SPY"], now)
        if not spy:
            raise ValueError("no SPY bars")
    except Exception as exc:  # quotes degrade the record, never erase it
        logger.warning("earnings discovery: prices unavailable (%s)", type(exc).__name__)
        return {}, {}, {"status": "failed", "note": type(exc).__name__, "requested": len(wanted), "priced": 0}
    found = {symbol: finished_bars(frames[symbol], now) for symbol in wanted if symbol in frames}
    found = {symbol: bars for symbol, bars in found.items() if bars}
    sessions = _session_calendar(spy, found)
    for symbol, bars in found.items():
        prior = _prior(bars, sessions, len(sessions))
        if prior is not None:
            pool[symbol]["avg_dollar_volume"] = round(prior[0])
    # "outage": the request failed or was never made; "unavailable": no bars.
    outage = len({s for s in unread if s in set(wanted)} - set(found))
    unavailable = len(wanted) - len(found) - outage
    if outage:
        status = "partial" if found else "failed"
    else:
        status = "unavailable" if unavailable > len(wanted) * MISSING_SHARE else "ok"
    if status != "ok":
        logger.warning("earnings discovery: priced %d of %d names (%d outage, %d without bars)",
                       len(found), len(wanted), outage, unavailable)
    return spy, found, {"status": status, "requested": len(wanted), "priced": len(found),
                        "outage": outage, "unavailable": unavailable}


def _session_calendar(spy: dict, found: Mapping[str, dict]) -> list[str]:
    """Every date any series has a bar: a day SPY alone lacks is a session."""
    return sorted(set(spy).union(*found.values()))


def follow_all(pool: dict, spy: dict, found: Mapping[str, dict], slot_date: date) -> None:
    """Extend the follow-up of every priced disclosure within retention. An
    older one is only awaiting its archive, which may already be published:
    changing it would make every retry differ from that file."""
    sessions, retained = _session_calendar(spy, found), _retained_since(slot_date)
    for symbol, bars in found.items():
        row = pool[symbol]
        for disclosure in row["disclosures"]:
            if disclosure["file_date"] >= retained:
                disclosure["followup"] = follow_up(disclosure, row["leads"], bars, spy, sessions=sessions)


# ---------------------------------------------------------------------------
# Acceptance times
# ---------------------------------------------------------------------------


def _acceptances(data: object, cik: int, now: datetime) -> dict[str, datetime]:
    """accession -> acceptance instant of the issuer's 8-Ks, from its EDGAR
    submissions. A naive or future stamp is left out; another CIK raises."""
    if int(data["cik"]) != cik:  # type: ignore[index]
        raise ValueError("submissions are for another CIK")
    recent = data["filings"]["recent"]  # type: ignore[index]
    out = {}
    for accession, form, raw in zip(recent["accessionNumber"], recent["form"], recent["acceptanceDateTime"],
                                    strict=True):
        if form != "8-K":
            continue
        try:
            stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if stamp.tzinfo is not None and stamp <= now:
            out[accession] = stamp.astimezone(timezone.utc)
    return out


def enrich_acceptance(pool: dict, slot_date: date, now: datetime, user_agent: str, get: news_feed.SecGet) -> dict:
    """Look up EDGAR acceptance times for recent disclosures with no calendar
    timing: one request per issuer, bounded in count and time, fresh and liquid
    names first. Persists ``accepted_at``; returns the lookup coverage."""
    pending: dict[str, list[dict]] = {}
    for symbol, row in pool.items():
        need = [d for d in row["disclosures"]
                if d["file_date"] >= _active_since(slot_date) and not d.get("accepted_at")
                and _calendar_release(d["file_date"], row["leads"]) is None]
        if need and row.get("cik"):
            pending[symbol] = need

    def rank(symbol: str) -> tuple:
        row = pool[symbol]
        newest = max(d["file_date"] for d in pending[symbol])
        volume = row.get("avg_dollar_volume") or 0
        return (row.get("lookup_misses", 0), newest < _fresh_since(slot_date), volume < LIQUIDITY_USD,
                not row["mentions"], -volume, symbol)

    wanted = sum(map(len, pending.values()))
    deadline = time.monotonic() + ACCEPT_BUDGET_S
    requests = failures = answered = resolved = 0
    for symbol in sorted(pending, key=rank):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or requests >= ACCEPT_MAX_REQUESTS or failures >= ACCEPT_MAX_FAILURES:
            break
        cik = pool[symbol]["cik"]
        url = news_feed.SUBMISSIONS_URL.format(cik=cik)
        requests += 1
        try:
            accepted = _acceptances(_bounded(lambda url=url: get(url, user_agent), remaining), cik, now)
        except Exception as exc:
            logger.warning("earnings discovery: acceptance lookup failed (%s)", type(exc).__name__)
            failures += 1
            # An issuer's own bad data must not hold the front of the queue.
            pool[symbol]["lookup_misses"] = pool[symbol].get("lookup_misses", 0) + 1
            continue
        failures = 0
        answered += 1
        for disclosure in pending[symbol]:
            stamp = accepted.get(disclosure["adsh"])
            if stamp is None:
                pool[symbol]["lookup_misses"] = pool[symbol].get("lookup_misses", 0) + 1
                continue
            disclosure["accepted_at"] = to_utc_iso(stamp)
            disclosure["accepted_basis"] = "edgar-submissions"
            resolved += 1
    status = "ok" if resolved == wanted else "failed" if requests and not answered else "partial"
    return {"status": status, "wanted": wanted, "resolved": resolved, "requests": requests}


def timing_counts(pool: dict, slot_date: date) -> dict[str, int]:
    """Recent disclosures' follow-ups by the evidence that dated D1."""
    counts = {"calendar": 0, "acceptance": 0, "fallback": 0, "unfollowed": 0}
    for row in pool.values():
        for disclosure in row["disclosures"]:
            if disclosure["file_date"] < _active_since(slot_date):
                continue
            basis = (disclosure.get("followup") or {}).get("basis")
            key = ("unfollowed" if basis is None else "acceptance" if basis == "acceptance"
                   else "calendar" if _evidenced(basis) else "fallback")
            counts[key] += 1
    return counts


# ---------------------------------------------------------------------------
# Pool, priority, report
# ---------------------------------------------------------------------------


def _row(pool: dict, symbol: str, companies: Companies | None, observed: str) -> dict:
    row = pool.get(symbol)
    if row is None:
        cik = companies.by_symbol.get(symbol) if companies else None
        row = pool[symbol] = {"cik": cik, "name": companies.by_cik[cik][0] if cik else "",
                              "first_observed_at": observed, "leads": {}, "disclosures": [], "mentions": []}
    row["last_observed_at"] = observed
    return row


def merge(pool: dict, companies: Companies | None, leads: list[dict], disclosures: list[dict],
          mentions: list[dict], slot_date: date, observed: str, calendar_complete: bool) -> int:
    """Fold the day's observations in (first observation kept); returns the
    number of calendar symbols SEC does not map to a US common listing."""
    unmapped = set()
    fresh: dict[str, dict[str, dict]] = {}
    for lead in leads:
        symbol = lead["symbol"].replace(".", "-")
        if companies is None or symbol not in companies.by_symbol or not plain_us_symbol(symbol):
            unmapped.add(symbol)
            continue
        fresh.setdefault(symbol, {})[lead["date"]] = {"timing": lead["timing"]}
    # A complete, mappable read supersedes every future date it no longer lists:
    # moved within the window, beyond it, or withdrawn.
    if calendar_complete and companies is not None:
        for symbol, row in pool.items():
            listed = fresh.get(symbol, {})
            row["leads"] = {d: v for d, v in row["leads"].items() if d < slot_date.isoformat() or d in listed}
    for symbol, days in fresh.items():
        row = _row(pool, symbol, companies, observed)
        for day, lead in days.items():
            old = row["leads"].get(day, {})
            row["leads"][day] = {"timing": lead["timing"] or old.get("timing"),
                                 "first_observed_at": old.get("first_observed_at", observed)}
    for item in disclosures:
        row = _row(pool, item["symbol"], companies, observed)
        if all(d["adsh"] != item["adsh"] for d in row["disclosures"]):
            row["disclosures"].append({**{k: item[k] for k in ("adsh", "file_date", "url")},
                                       "first_observed_at": observed})
    for item in mentions:
        row = _row(pool, item["symbol"], companies, observed)
        if all((m["brief"], m["sha256"]) != (item["brief"], item["sha256"]) for m in row["mentions"]):
            row["mentions"].append({**{k: item[k] for k in ("brief", "sha256", "matched")},
                                    "first_observed_at": observed})
    return len(unmapped)


def _plain_opener(name: str, flags: int) -> int:
    """For ``open``: a symlink is not followed and a FIFO does not block."""
    return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def _holds(path: Path, data: bytes, on_sync_error: Callable[[], None],
           own: os.stat_result | None = None) -> bool | None:
    """Whether ``path`` is a regular file of exactly ``data`` (and the file
    ``own``, if given), synced here since its writer may not have done so; None
    only when opening it finds nothing (ENOENT). Any other error raises, a
    failed sync after ``on_sync_error()``."""
    try:
        handle = open(path, "rb", opener=_plain_opener)  # noqa: SIM115 — closed by the with below
    except FileNotFoundError:
        return None
    with handle:
        opened = os.fstat(handle.fileno())
        if own is not None and not os.path.samestat(opened, own):
            return False
        if not stat.S_ISREG(opened.st_mode) or handle.read(len(data) + 1) != data:
            return False
        try:
            os.fsync(handle.fileno())  # the descriptor just read, not a reopened path
        except OSError:
            on_sync_error()  # recorded here: a failing close would replace this error
            raise
        return True


def _make_dir(path: Path) -> None:
    """Create ``path``, and missing parents, unless it is a directory already.
    ``mkdir(exist_ok=True)`` would also hide any other error, such as EIO, when
    the directory exists."""
    try:
        path.mkdir(parents=True)
    except FileExistsError:
        if not stat.S_ISDIR(os.stat(path).st_mode):
            raise


def _link_new(path: Path, data: bytes) -> os.stat_result | None:
    """Link a new synced file of ``data`` at ``path`` and return its identity;
    None when the name is taken, which is left as it is. Raises when the
    temporary name cannot be removed: it may be a writable alias of ``path``,
    which stays."""
    _make_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            own = os.fstat(handle.fileno())
        try:
            os.link(tmp_name, path)  # unlike a rename, fails when the name is taken
        except FileExistsError:
            own = None
    except BaseException:
        _drop_temporary(tmp_name, suppress=True)  # the first error is the one to report
        raise
    _drop_temporary(tmp_name)
    return own


def _drop_temporary(name: str, suppress: bool = False) -> None:
    try:
        os.unlink(name)
    except OSError as exc:
        logger.warning("earnings discovery: leftover %s not removed (%s) — it may be another name of a published "
                       "file: do not edit it (specs/earnings-discovery.md)", name, type(exc).__name__)
        if not suppress:
            raise


def _ack_path(path: Path) -> Path:
    return path.with_name(path.name + ".republish")


def _stray_acknowledgement(path: Path) -> bool:
    """Whether anything has the acknowledgement's name although ``path`` has no
    recorded failure, with a warning; True also when that cannot be checked. It
    is left there: an attempt now could fail a sync, and an acknowledgement older
    than that failure must not answer it."""
    ack = _ack_path(path)
    try:
        os.lstat(ack)
        found = "present"
    except FileNotFoundError:
        return False
    except OSError as exc:
        found = f"not checked: {type(exc).__name__}"
    logger.warning("earnings discovery: archive %s has no recorded sync failure, but %s may be stale (%s): not "
                   "archived until the operator has checked and removed it (specs/earnings-discovery.md)",
                   path.name, ack.name, found)
    return True


def _acknowledged(path: Path) -> bool:
    """Use up the operator's one-time permission to republish ``path``: the empty
    directory ``<name>.republish`` beside it. False, with a warning, when it is
    absent or invalid or its removal is not synced."""
    ack = _ack_path(path)
    try:
        os.rmdir(ack)  # refuses a symlink, a file and a directory with content
        _sync_dir(path.parent)
    except OSError as exc:
        logger.warning("earnings discovery: archive %s failed a sync earlier and is not trusted: the operator must "
                       "move it aside and create %s (%s; specs/earnings-discovery.md)",
                       path.name, ack.name, type(exc).__name__)
        return False
    return True


def _publish_once(path: Path, data: bytes, suspect: bool, on_sync_error: Callable[[], None]) -> str | None:
    """Create ``path`` with ``data``, never replacing what is there: "fresh" when
    linked here, "reused" when an equal file was there first, None when it does
    not hold exactly ``data``. Either way it was read back and synced. For a
    ``suspect`` path only a file linked here counts."""
    if not suspect:
        held = _holds(path, data, on_sync_error)
        if held is not None:
            return "reused" if held else None
    own = _link_new(path, data)
    if own is None and suspect:
        return None
    if _holds(path, data, on_sync_error, own) is not True:
        return None
    return "reused" if own is None else "fresh"  # reused: another writer won the link


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _recovery_copy(root: Path, stem: str, data: bytes) -> Path:
    """Write ``data`` to a new, synced and verified
    ``disclosure_recovery/<stem>.<32 hex>.json``. Any failure raises, after
    removing (best effort) the file linked here and no other."""
    path = root / "disclosure_recovery" / f"{stem}.{uuid.uuid4().hex}.json"
    own = _link_new(path, data)
    if own is None:
        raise FileExistsError(path.name)
    try:
        if _holds(path, data, lambda: None, own) is not True:
            raise OSError("recovery copy does not read back")
        _sync_dir(path.parent)
        _sync_dir(root)  # disclosure_recovery/ itself may be new
    except OSError:
        with contextlib.suppress(OSError):
            if os.path.samestat(os.lstat(path), own):
                os.unlink(path)
        raise
    return path


def _archive(root: Path, symbol: str, row: dict, disclosure: dict) -> bool:
    """Write an aging disclosure once to ``disclosures/<accession>.<symbol>.json``.
    True only when that file holds exactly this record and both it and its
    directory entries are synced. A file that was already there may hide an
    earlier failed writeback, which no marker need record, so it also takes a new
    recovery copy.

    A failed sync of that file puts the accession in ``row["archive_unsynced"]``:
    Linux may then mark the unwritten pages clean, so a later read and sync of
    the same file prove nothing. Only a file published here afterwards clears it,
    and each attempt, even with nothing at the path, uses up an acknowledgement
    from the operator. One that is there before any failure is recorded blocks
    the attempt instead."""
    adsh = str(disclosure.get("adsh"))
    if not (_ACCESSION_RE.fullmatch(adsh) and _SYMBOL_RE.fullmatch(symbol)):
        logger.warning("earnings discovery: a disclosure without a safe archive name stays in the pool")
        return False
    path = root / "disclosures" / f"{adsh}.{symbol}.json"
    content = _dump({"schema": 1, "symbol": symbol, "cik": row.get("cik"), "name": row.get("name"),
                     "disclosure": disclosure})
    suspect = adsh in row.get("archive_unsynced", [])
    if not _acknowledged(path) if suspect else _stray_acknowledgement(path):
        return False
    step = "archive"

    def mark() -> None:
        row["archive_unsynced"] = sorted({*row.get("archive_unsynced", []), adsh})

    try:
        data = content.encode("utf-8")
        published = _publish_once(path, data, suspect, mark)
        if published is None:
            logger.warning("earnings discovery: archive %s %s", path.name,
                           "failed a sync earlier and is not trusted: move it aside and acknowledge again "
                           "(specs/earnings-discovery.md)" if suspect else "differs and is not overwritten")
            return False
        _sync_dir(path.parent)
        _sync_dir(root)  # disclosures/ itself may be new
        if published == "reused":
            step = "recovery copy of archive"
            copy = _recovery_copy(root, path.stem, data)
            logger.info("earnings discovery: archive %s was already there — also kept as %s/%s",
                        path.name, copy.parent.name, copy.name)
    except (OSError, ValueError) as exc:
        logger.warning("earnings discovery: %s %s failed (%s)%s", step, path.name, type(exc).__name__,
                       " — its acknowledgement is used up" if suspect else "")
        return False
    if suspect:
        row["archive_unsynced"].remove(adsh)
    return True


def _prune(root: Path, pool: dict, cutoff: str) -> None:
    """Drop leads, mentions and disclosures older than ``cutoff``, and rows left
    empty. Each disclosure, with its follow-up as last computed, is archived
    first and stays in the pool while that fails. Leads and mentions are not
    archived: only what a dated snapshot listed survives. Call under the writer
    lock."""
    for symbol, row in list(pool.items()):
        row["leads"] = {d: v for d, v in row["leads"].items() if d >= cutoff}
        row["disclosures"] = [d for d in row["disclosures"]
                              if d["file_date"] >= cutoff or not _archive(root, symbol, row, d)]
        row["mentions"] = [m for m in row["mentions"] if m["brief"][:10] >= cutoff]
        if not row["disclosures"]:
            row.pop("lookup_misses", None)  # the next filing starts afresh
        if not (row["leads"] or row["disclosures"] or row["mentions"]):
            del pool[symbol]


def trading_pool(pool_dir: Path, slot_date: date) -> tuple[set[str] | None, dict]:
    """``(the US trading pool's symbols, coverage)``: all layers but removed,
    None when unread. An earlier day's pool is usable but marked ``stale``."""
    from pipeline.contracts.pool import read_pool

    try:
        result = read_pool(pool_dir, "us", slot_date)
    except Exception as exc:
        logger.warning("earnings discovery: trading pool unreadable (%s)", type(exc).__name__)
        return None, {"status": "failed"}
    if result.pool is None or result.staleness == "absent":
        return None, {"status": "failed"}
    as_of = result.as_of_date.isoformat()
    if result.staleness != "fresh":
        logger.warning("earnings discovery: comparing against the stale trading pool of %s", as_of)
    held = {e.ticker.upper().replace(".", "-")
            for layer in (result.pool.core, result.pool.opportunity, result.pool.watch) for e in layer}
    return held, {"status": "ok" if result.staleness == "fresh" else "stale", "as_of": as_of}


def prioritise(pool: dict, sics: Mapping[str, str], held: set[str] | None, slot_date: date) -> list[dict]:
    """The day's ordered candidate list, each with its tier and reasons."""
    since = _active_since(slot_date)
    horizon = (slot_date + timedelta(days=CALENDAR_DAYS)).isoformat()
    active = {s: sorted((d for d in row["disclosures"] if d["file_date"] >= since),
                        key=lambda d: (d["file_date"], d["adsh"])) for s, row in pool.items()}
    # An issuer's several filings reconcile to one: the latest that broke out,
    # else the latest, so a tier-1 name shows the breakout that ranks it.
    breakouts = {s: [d for d in rows if (d.get("followup") or {}).get("breakout")] for s, rows in active.items()}

    leaders: dict[str, str] = {}
    for symbol in sorted((s for s in pool if breakouts[s]),
                         key=lambda s: (-date.fromisoformat(breakouts[s][-1]["file_date"]).toordinal(), s)):
        sic = sics.get(str(pool[symbol].get("cik")))
        if sic:
            leaders.setdefault(sic, symbol)
    out = []
    for symbol, row in pool.items():
        latest = (breakouts[symbol] or active[symbol] or [None])[-1]
        upcoming = min((d for d in row["leads"] if slot_date.isoformat() <= d <= horizon), default=None)
        recent = [m for m in row["mentions"]
                  if m["brief"][:10] >= (slot_date - timedelta(days=ACTIVE_DAYS)).isoformat()]
        peer = None if latest else leaders.get(sics.get(str(row.get("cik"))) or "")
        if latest:
            tier = 1 if breakouts[symbol] else 2
        elif peer and (upcoming or recent):
            tier = 3
        elif recent:
            tier = 4
        elif upcoming:
            tier = 5
        else:
            continue
        reasons = ([f"8-K 2.02 {latest['file_date']}"] if latest else []) + (
            [f"peer of {peer}"] if tier == 3 else []) + (
            [f"brief {m['brief']}" for m in recent]) + ([f"calendar {upcoming}"] if upcoming else [])
        out.append({"symbol": symbol, "tier": tier, "reasons": reasons, "name": row["name"],
                    "in_trading_pool": None if held is None else symbol in held,
                    "upcoming": upcoming, "avg_dollar_volume": row.get("avg_dollar_volume"),
                    "disclosure": latest, "mentions": recent, "first_observed_at": row["first_observed_at"]})
    fresh = _fresh_since(slot_date)

    def order(c: dict) -> tuple:
        filed = c["disclosure"]["file_date"] if c["disclosure"] else ""
        return (c["tier"], filed < fresh, bool(c["in_trading_pool"]),
                -date.fromisoformat(filed).toordinal() if filed else 0,
                -(c["avg_dollar_volume"] or -1), c["symbol"])

    out.sort(key=order)
    return out


def _shortlist(rows: list[dict], label: Callable[[dict], str] = lambda c: c["symbol"]) -> str:
    names = "、".join(label(c) for c in rows[:DIGEST_NAMES])
    extra = len(rows) - DIGEST_NAMES
    return names + (f" 等（另 {extra} 只）" if extra > 0 else "")


def _move(candidate: dict) -> str:
    follow = candidate["disclosure"].get("followup") or {}
    moves = " ".join(f"{k} {v * 100:+.1f}%" for k, v in sorted(
        (follow.get("checkpoints") or {}).items(), key=lambda kv: int(kv[0][1:])) if isinstance(v, float))
    marks = ("突破" if follow.get("breakout") else "") + ("反转" if follow.get("reversal") else "")
    symbol = candidate["symbol"] + ("†" if follow.get("basis") == FALLBACK_BASIS else "")
    return " ".join(part for part in (symbol, marks, moves) if part)


_STATUS_WORDS = {"ok": "正常", "partial": "不完整", "failed": "失败", "empty": "无数据", "skipped": "未运行",
                 "unavailable": "缺数据"}


def _source(coverage: dict, key: str, name: str) -> str:
    read = coverage[key]
    text = f"{name} {_STATUS_WORDS.get(read['status'], '未知')}"
    if key == "prices" and read.get("priced", 0) < read.get("requested", 0):
        text += f" {read['priced']}/{read['requested']}"
    return text


def _whole_items(prefix: Callable[[list[str]], str], items: list[str], limit: int) -> str:
    """``prefix`` + up to ``limit`` whole items, as many as the line holds: a
    number is never cut; a ``等`` marks any left out."""
    kept: list[str] = []
    for item in items[:limit]:
        if len(prefix([*kept, item]) + "；".join([*kept, item]) + " 等") > DIGEST_LINE_CHARS:
            break
        kept.append(item)
    return prefix(kept) + "；".join(kept) + (" 等" if len(kept) < len(items) else "")


def digest_text(candidates: list[dict], coverage: dict) -> list[str]:
    """Bounded research-only lines: symbols, numbers and fixed words only."""
    disclosed = [c for c in candidates if c["tier"] <= 2]
    lines = ["🔎 财报发现（仅研究，不下单、不改交易池）"]
    if disclosed:
        lines.append(f"• 已披露 8-K 2.02（未必为最终业绩）{len(disclosed)} 只："
                     + _shortlist(disclosed, lambda c: c["symbol"] + ("★" if c["tier"] == 1 else "")))
    followed = [c for c in disclosed if any(
        isinstance(v, float) for v in ((c["disclosure"].get("followup") or {}).get("checkpoints") or {}).values())]
    followed.sort(key=lambda c: not (c["tier"] == 1 or c["disclosure"]["followup"].get("reversal")))
    if followed:
        def head(moves: list[str]) -> str:
            legend = "★突破仅供复核" + ("；†发布时点未知，按申报次日" if any("†" in m for m in moves) else "")
            return f"• 相对 SPY 跟踪（{legend}）："

        lines.append(_whole_items(head, [_move(c) for c in followed], DIGEST_FOLLOWED))
    others = [c for c in candidates if c["tier"] in (3, 4)]
    if others:
        lines.append(f"• 同行/简报提及 {len(others)} 只：{_shortlist(others)}")
    upcoming = [c for c in candidates if c["tier"] == 5]
    if upcoming:
        lines.append(f"• 待发布（日历线索，未核实）{len(upcoming)} 只：{_shortlist(upcoming)}")
    missed = [c for c in candidates if c["tier"] <= 4 and c["in_trading_pool"] is False]
    compared = coverage.get("pool") or {}
    old = f"（{compared['as_of'][5:]} 旧池）" if compared.get("status") == "stale" else ""
    if any(c["in_trading_pool"] is None for c in candidates):
        lines.append("• 交易股票池未读到，无法比较遗漏")
    elif missed:
        lines.append(f"• 交易股票池{old}未覆盖 {len(missed)} 只：{_shortlist(missed)}")
    elif old:
        lines.append(f"• 交易股票池{old}非当日，遗漏比较仅供参考")
    sec = coverage["sec"]
    # Sorted as full dates, so the latest stay latest across a new year.
    holes = sorted({*sec.get("incomplete_dates", []), *sec.get("gap_dates", [])})
    missing = "、".join(d[5:10] for d in holes[-DIGEST_HOLES:])
    if len(holes) > DIGEST_HOLES:
        missing = f"{len(holes)} 天，仅列最近 {DIGEST_HOLES} 天：{missing}"
    fallback = (coverage.get("timing") or {}).get("fallback")
    lines.append("• 来源：" + " · ".join(
        _source(coverage, key, name)
        for key, name in (("calendar", "日历"), ("sec", "SEC"), ("briefs", "简报"), ("prices", "行情")))
        + (f"（SEC 缺 {missing}）" if holes else "")
        + (f"（时点未知按申报次日 {fallback} 条）" if fallback else ""))
    return [line[:DIGEST_LINE_CHARS] for line in lines[:DIGEST_MAX_LINES]]


def digest_lines(state_dir: str | Path, slot_date: date) -> list[str]:
    """The date's persisted digest lines, bounded again on read; [] if none."""
    try:
        lines = _read_json(root_dir(state_dir) / "reports" / f"{slot_date.isoformat()}.json")["digest_lines"]
        return [_clean(line, DIGEST_LINE_CHARS) for line in lines[:DIGEST_MAX_LINES] if isinstance(line, str)]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("earnings discovery: report unreadable (%s)", type(exc).__name__)
        return []


def _write_report(root: Path, slot_date: date, observed: str, lines: list[str]) -> None:
    atomic_write(root / "reports" / f"{slot_date.isoformat()}.json",
                 _dump({"observed_at": observed, "digest_lines": lines}))


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def run(state_dir: str | Path, brief_dir: str | Path, pool_dir: str | Path, *, slot_date: date | None = None,
        now: datetime | None = None, user_agent: str | None = None, sec_get: news_feed.SecGet | None = None,
        prices: bool = True) -> dict | None:
    """Observe today's sources, update the pool, write the day's snapshot and
    report. Returns the snapshot; None when another run holds the lock.
    Raises ``ValueError`` for another date than today in New York (E5)."""
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(NEW_YORK).date()
    slot_date = slot_date or today
    if slot_date != today:
        raise ValueError(f"earnings discovery observes today only ({today}), not {slot_date}")
    user_agent = (user_agent or os.environ.get(news_feed.SEC_USER_AGENT_ENV) or "").strip()
    if not user_agent:
        raise ValueError(f"{news_feed.SEC_USER_AGENT_ENV} is not set")
    root = root_dir(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".lock", "w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.info("earnings discovery: another run holds the lock")
            return None
        return _run_locked(root, Path(brief_dir), Path(pool_dir), slot_date, now, user_agent,
                           sec_get or news_feed.default_sec_get, prices)


_STATUS_RANK = {"ok": 3, "partial": 2, "unavailable": 2, "stale": 2, "empty": 1}  # anything else: 0


_SOURCES = ("calendar", "sec", "briefs", "prices", "pool")


def _read_snapshot(path: Path, slot_date: date) -> dict | None:
    """The day's recorded snapshot; None only when opening it finds none
    (ENOENT). Raises when it cannot be read or is malformed: it can then be
    neither compared nor named in the archive."""
    try:
        try:
            handle = open(path, encoding="utf-8", opener=_plain_opener)  # noqa: SIM115 — closed by the with below
        except FileNotFoundError:
            return None
        with handle:
            record = json.load(handle)
        coverage = record.get("coverage") if isinstance(record, dict) else None
        if not (isinstance(coverage, dict)
                and type(record.get("schema")) is int and record["schema"] == 1  # true and 1.0 also equal 1
                and all(isinstance(coverage.get(key), dict) and isinstance(coverage[key].get("status"), str)
                        for key in _SOURCES)
                and isinstance(record.get("candidates"), list)
                and record.get("slot_date") == slot_date.isoformat()
                and isinstance(record.get("observed_at"), str) and _INSTANT_RE.fullmatch(record["observed_at"])):
            raise ValueError(f"malformed snapshot {path.name}")
        # A real instant, not just its shape. Newer fromisoformat() takes 24:00:00; strptime never does.
        datetime.strptime(record["observed_at"], "%Y-%m-%dT%H:%M:%SZ")
        return record
    except (OSError, ValueError) as exc:
        logger.warning("earnings discovery: snapshot %s unreadable (%s) — it and its report are left as they are",
                       path.name, type(exc).__name__)
        raise


def _archive_snapshot(path: Path, observed_at: str) -> None:
    """Hard-link the snapshot to ``archive/<date>.<observed_at>[.N].json``, never
    over another revision, and sync. ``path`` stays until it is replaced; the
    link of a run that failed in between is used again. Any error raises."""
    folder = path.parent / "archive"
    _make_dir(folder)
    target, counter = folder / f"{path.stem}.{observed_at}{path.suffix}", 1
    while True:
        try:
            os.link(path, target)
            break
        except FileExistsError:
            if os.path.samestat(os.lstat(path), os.lstat(target)):
                break
            counter += 1
            target = folder / f"{path.stem}.{observed_at}.{counter}{path.suffix}"
    _sync_dir(folder)
    _sync_dir(path.parent)  # archive/ itself may be new


def _worse(coverage: dict, previous: dict | None) -> list[str]:
    """The sources this run read worse than the day's recorded one."""
    before = (previous or {}).get("coverage") or {}

    def rank(record: dict, key: str) -> int:
        return _STATUS_RANK.get((record.get(key) or {}).get("status"), 0)

    return [key for key in _SOURCES if rank(coverage, key) < rank(before, key)]


def _run_locked(root: Path, brief_dir: Path, pool_dir: Path, slot_date: date, now: datetime,
                user_agent: str, get: news_feed.SecGet, prices: bool) -> dict:
    observed = to_utc_iso(now)
    try:
        os.stat(root / "reports" / f"{slot_date.isoformat()}.json")
    except FileNotFoundError:
        # What a digest sent before this run ends says.
        _write_report(root, slot_date, observed, ["🔎 财报发现（仅研究）：本次运行未完成"])
    except OSError as exc:  # there may be a report: no placeholder over it
        logger.warning("earnings discovery: report not checked (%s)", type(exc).__name__)
    try:
        stored = open(root / "pool.json", encoding="utf-8")  # noqa: SIM115 — closed by the with below
    except FileNotFoundError:
        pool, done, sics = {}, {}, {}
    else:
        with stored:
            state = json.load(stored)
        pool, done, sics = state["candidates"], state["sec_days"], state["sics"]

    leads, calendar = fetch_calendar(slot_date)
    disclosures: list[dict] = []
    mentions: list[dict] = []
    sec = {"status": "failed", "incomplete_dates": [], "gap_dates": []}
    briefs = {"status": "failed", "briefs": 0, "mentions": 0}
    companies = None
    try:
        companies = _bounded(lambda: load_companies(root, user_agent, now, get), COMPANIES_BUDGET_S)
    except Exception as exc:
        logger.warning("earnings discovery: SEC ticker map unavailable (%s)", type(exc).__name__)
    if companies is not None:
        try:
            disclosures, seen_sics, sec = fetch_disclosures(slot_date, user_agent, companies, done, get)
            sics.update({str(cik): sic for cik, sic in seen_sics.items()})
        except Exception as exc:
            logger.warning("earnings discovery: SEC disclosures failed (%s)", type(exc).__name__)
        try:
            mentions, briefs = read_mentions(brief_dir, slot_date, companies)
        except Exception as exc:
            logger.warning("earnings discovery: brief mentions failed (%s)", type(exc).__name__)

    unmapped = merge(pool, companies, leads, disclosures, mentions, slot_date, observed,
                     calendar["status"] == "ok")
    calendar["unmapped"] = unmapped
    _prune(root, pool, _retained_since(slot_date))
    state = {"schema": 1, "candidates": pool, "sec_days": done, "sics": sics}
    if any(row.get("archive_unsynced") for row in pool.values()):
        atomic_write(root / "pool.json", _dump(state))  # the kernel may not report that error again
    # Bars first: liquidity orders the acceptance lookups, and the follow-up
    # needs the times they find.
    spy, found, price = read_prices(pool, slot_date, now) if prices else ({}, {}, {"status": "skipped"})
    try:
        lookup = enrich_acceptance(pool, slot_date, now, user_agent, get)
    except Exception as exc:
        logger.warning("earnings discovery: acceptance lookups failed (%s)", type(exc).__name__)
        lookup = {"status": "failed"}
    follow_all(pool, spy, found, slot_date)
    held, compared = trading_pool(pool_dir, slot_date)
    coverage = {"calendar": calendar, "sec": sec, "briefs": briefs, "prices": price,
                "timing": {**lookup, **timing_counts(pool, slot_date)}, "pool": compared}
    candidates = prioritise(pool, sics, held, slot_date)
    snapshot = {"schema": 1, "slot_date": slot_date.isoformat(), "observed_at": observed,
                "coverage": coverage, "candidates": candidates}

    atomic_write(root / "pool.json", _dump(state))
    path = root / "snapshots" / f"{slot_date.isoformat()}.json"
    previous = _read_snapshot(path, slot_date)
    worse = _worse(coverage, previous)
    if worse:
        # pool.json keeps what this run did see; the day's record stays whole.
        logger.warning("earnings discovery: %s read worse than before — the earlier snapshot and report are kept",
                       ", ".join(worse))
        _write_report(root, slot_date, previous["observed_at"],
                      digest_text(previous["candidates"], previous["coverage"]))
        return snapshot
    if previous is None or {**previous, "observed_at": observed} != json.loads(_dump(snapshot)):
        if previous is not None:
            _archive_snapshot(path, previous["observed_at"])
        atomic_write(path, _dump(snapshot))
    _write_report(root, slot_date, observed, digest_text(candidates, coverage))
    return snapshot


def main(argv: list[str] | None = None) -> int:
    """Manual preview into an isolated state dir: no model, no message."""
    from pipeline.config import load_config
    from pipeline.orchestrator import _load_repo_dotenv

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--state-dir", required=True, type=Path, help="isolated directory, not the live state")
    parser.add_argument("--brief-dir", type=Path, help="macro briefs (default: configured)")
    parser.add_argument("--pool-dir", type=Path, help="trading pools (default: configured)")
    parser.add_argument("--no-prices", action="store_true", help="skip the Alpaca read")
    args = parser.parse_args(argv)
    _load_repo_dotenv()  # keys and the SEC agent, as the orchestrator reads them
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    config = load_config()
    state = args.state_dir.expanduser().resolve()
    live = Path(config.state_dir).resolve()
    if state == live or live in state.parents:
        print("--state-dir must be outside the live state dir", file=sys.stderr)
        return 2
    try:
        snapshot = run(state, args.brief_dir or config.macro_brief_dir, args.pool_dir or config.pool_dir,
                       prices=not args.no_prices)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if snapshot is None:
        return 1
    print("\n".join(digest_lines(state, date.fromisoformat(snapshot["slot_date"]))))
    print(_dump(snapshot["coverage"]))
    print(f"full list: {root_dir(state) / 'snapshots' / (snapshot['slot_date'] + '.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

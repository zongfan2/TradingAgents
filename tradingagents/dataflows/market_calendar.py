"""The NYSE's regular trading days, computed from the exchange's own rules.

No table to maintain and no network read (specs/orchestrator.md "US market
holidays"). One-off closures (a day of mourning, a storm) are not known here:
such a day still counts as a session, so every reader must fail safe on a
session that has no data.

Standard library only, and nothing from this package: ``pipeline.common``
loads this file by its path, because importing it through ``tradingagents``
would run the package's ``__init__`` (a dotenv load, langchain) in the
orchestrator and the web UI, which must stay free of both.
"""

from __future__ import annotations

import functools
import re
from datetime import date, timedelta

_MONDAY, _THURSDAY = 0, 3

#: A US listing as Yahoo or the broker spells it: up to five letters and a
#: class share (BRK-B, BRK.B). Any other dotted suffix names another exchange
#: (SHOP.TO, VOD.L, 0700.HK), whose holidays are not known here.
_US_LISTING = re.compile(r"[A-Z]{1,5}(?:-[A-Z]{1,2}|\.[ABC])?")


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    """The ``n``-th ``weekday`` of the month."""
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _nearest_workday(day: date) -> date:
    """A Saturday holiday is observed on the Friday, a Sunday one on the Monday."""
    return day + timedelta(days={5: -1, 6: 1}.get(day.weekday(), 0))


def _easter(year: int) -> date:
    """Western Easter Sunday (the anonymous Gregorian algorithm)."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    last = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 19 * last) // 433
    month = (h + last - 7 * m + 90) // 25
    return date(year, month, (h + last - 7 * m + 33 * month + 19) % 32)


@functools.cache
def nyse_holidays(year: int) -> frozenset[date]:
    """The NYSE's regular full-day holidays of ``year``, on the days it
    observes them (a Saturday New Year's Day is not observed)."""
    new_year = date(year, 1, 1)
    days = {
        _nth(year, 1, _MONDAY, 3),  # Martin Luther King Jr. Day
        _nth(year, 2, _MONDAY, 3),  # Washington's Birthday
        _easter(year) - timedelta(days=2),  # Good Friday
        _nth(year, 6, _MONDAY, 1) - timedelta(days=7),  # Memorial Day: the last Monday of May
        _nearest_workday(date(year, 7, 4)),  # Independence Day
        _nth(year, 9, _MONDAY, 1),  # Labor Day
        _nth(year, 11, _THURSDAY, 4),  # Thanksgiving Day
        _nearest_workday(date(year, 12, 25)),  # Christmas Day
    }
    if new_year.weekday() != 5:
        days.add(_nearest_workday(new_year))
    if year >= 2022:
        days.add(_nearest_workday(date(year, 6, 19)))  # Juneteenth
    return frozenset(days)


def is_nyse_session(day: date) -> bool:
    """Whether the NYSE regularly trades on ``day`` (an early close counts)."""
    return day.weekday() < 5 and day not in nyse_holidays(day.year)


def last_nyse_session(day: date) -> date:
    """The latest regular session on or before ``day``."""
    while not is_nyse_session(day):
        day -= timedelta(days=1)
    return day


def is_us_listing(symbol: str) -> bool:
    """Whether ``symbol`` is spelled like a US listing (it then trades on the
    NYSE's days)."""
    return _US_LISTING.fullmatch(symbol.strip().upper()) is not None


def last_session(symbol: str, day: date) -> date:
    """The latest day on or before ``day`` on which ``symbol``'s market can
    have traded: a regular NYSE session for a US listing, a weekday for any
    other symbol. A holiday this does not know makes a reader see a missing
    session, never a complete one that is a session short."""
    if is_us_listing(symbol):
        return last_nyse_session(day)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day

"""The NYSE's regular trading days, computed from the exchange's own rules.

No table to maintain and no network read (specs/orchestrator.md "US market
holidays"). One-off closures (a day of mourning, a storm) are not known here:
such a day still counts as a session, so every reader must fail safe on a
session that has no data.
"""

from __future__ import annotations

import functools
from datetime import date, timedelta


@functools.cache
def nyse_holidays(year: int) -> frozenset[date]:
    """The NYSE's regular full-day holidays of ``year``, on the days it
    observes them (a Saturday New Year's Day is not observed)."""
    from pandas.tseries import holiday as h

    rules = [
        h.Holiday("New Year's Day", month=1, day=1, observance=h.sunday_to_monday),
        h.USMartinLutherKingJr,
        h.USPresidentsDay,
        h.GoodFriday,
        h.USMemorialDay,
        h.Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01", observance=h.nearest_workday),
        h.Holiday("Independence Day", month=7, day=4, observance=h.nearest_workday),
        h.USLaborDay,
        h.USThanksgivingDay,
        h.Holiday("Christmas", month=12, day=25, observance=h.nearest_workday),
    ]
    return frozenset(stamp.date() for rule in rules for stamp in rule.dates(f"{year}-01-01", f"{year}-12-31"))


def is_nyse_session(day: date) -> bool:
    """Whether the NYSE regularly trades on ``day`` (an early close counts)."""
    return day.weekday() < 5 and day not in nyse_holidays(day.year)


def last_nyse_session(day: date) -> date:
    """The latest regular session on or before ``day``."""
    while not is_nyse_session(day):
        day -= timedelta(days=1)
    return day


def previous_nyse_session(day: date) -> date:
    """The latest regular session strictly before ``day``."""
    return last_nyse_session(day - timedelta(days=1))

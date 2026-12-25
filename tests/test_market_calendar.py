"""The NYSE's regular calendar — specs/orchestrator.md "US market holidays"."""

from datetime import date

import pytest

from pipeline.common import closed_day
from tradingagents.dataflows import market_calendar as mc


@pytest.mark.unit
@pytest.mark.parametrize(("year", "days"), [
    # nyse.com/trade/hours-calendars, read 2026-12-25
    (2026, ((1, 1), (1, 19), (2, 16), (4, 3), (5, 25), (6, 19), (7, 3), (9, 7), (11, 26), (12, 25))),
    (2027, ((1, 1), (1, 18), (2, 15), (3, 26), (5, 31), (6, 18), (7, 5), (9, 6), (11, 25), (12, 24))),
])
def test_the_holidays_are_the_exchanges(year, days):
    assert sorted(mc.nyse_holidays(year)) == [date(year, m, d) for m, d in days]


@pytest.mark.unit
def test_the_observance_rules():
    # New Year's Day 2028 is a Saturday: observed on neither side of the weekend.
    assert mc.is_nyse_session(date(2027, 12, 31)) and mc.is_nyse_session(date(2028, 1, 3))
    assert date(2023, 1, 2) in mc.nyse_holidays(2023)  # a Sunday New Year's Day: Monday
    assert not any(d.month == 6 for d in mc.nyse_holidays(2021))  # Juneteenth: from 2022


@pytest.mark.unit
def test_sessions_around_a_holiday():
    assert mc.is_nyse_session(date(2026, 11, 27))  # an early close is a session
    assert not mc.is_nyse_session(date(2026, 11, 26)) and not mc.is_nyse_session(date(2026, 11, 28))
    assert mc.previous_nyse_session(date(2026, 12, 28)) == date(2026, 12, 24)  # Christmas and a weekend
    assert mc.last_nyse_session(date(2026, 12, 27)) == date(2026, 12, 24)
    assert mc.last_nyse_session(date(2026, 12, 24)) == date(2026, 12, 24)
    assert mc.previous_nyse_session(date(2027, 1, 4)) == date(2026, 12, 31)  # across the year


@pytest.mark.unit
def test_a_closed_day_is_per_session():
    christmas = date(2026, 12, 25)
    assert closed_day("us", christmas) == "a NYSE holiday" and closed_day("cn", christmas) is None
    assert closed_day("us", date(2026, 12, 26)) == closed_day("cn", date(2026, 12, 26)) == "a weekend"
    assert closed_day("us", date(2026, 12, 28)) is None

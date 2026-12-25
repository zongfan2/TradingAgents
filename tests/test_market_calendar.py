"""The NYSE's regular calendar — specs/orchestrator.md "US market holidays"."""

import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from pipeline.common import closed_day, slot_days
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
def test_the_rules_agree_with_pandas():
    from pandas.tseries import holiday as h

    rules = [
        h.Holiday("New Year's Day", month=1, day=1, observance=h.sunday_to_monday),
        h.USMartinLutherKingJr, h.USPresidentsDay, h.GoodFriday, h.USMemorialDay,
        h.Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01", observance=h.nearest_workday),
        h.Holiday("Independence Day", month=7, day=4, observance=h.nearest_workday),
        h.USLaborDay, h.USThanksgivingDay,
        h.Holiday("Christmas", month=12, day=25, observance=h.nearest_workday),
    ]
    for year in range(1986, 2101):
        days = {stamp.date() for rule in rules for stamp in rule.dates(f"{year}-01-01", f"{year}-12-31")}
        assert mc.nyse_holidays(year) == {d for d in days if d.weekday() < 5}, year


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
    assert mc.last_nyse_session(date(2026, 12, 27)) == date(2026, 12, 24)  # Christmas and a weekend
    assert mc.last_nyse_session(date(2026, 12, 24)) == date(2026, 12, 24)
    assert mc.last_nyse_session(date(2027, 1, 3)) == date(2026, 12, 31)  # across the year


@pytest.mark.unit
def test_only_a_us_listing_follows_the_nyse():
    from pipeline.settle import _MARKET_HOURS

    thanksgiving, sunday = date(2026, 11, 26), date(2026, 11, 29)
    for symbol in ("NVDA", "nvda", "BRK-B", "BRK.B", "SPY"):
        assert mc.last_session(symbol, thanksgiving) == date(2026, 11, 25), symbol
    for suffix in (*_MARKET_HOURS, ".DE", ".PA"):  # their own markets traded that day
        assert mc.last_session(f"SHOP{suffix}", thanksgiving) == thanksgiving, suffix
        assert mc.last_session(f"SHOP{suffix}", sunday) == date(2026, 11, 27), suffix


@pytest.mark.unit
def test_slot_days_count_a_session_s_own_days():
    before, after = date(2026, 11, 25), date(2026, 11, 30)  # around Thanksgiving and a weekend
    assert slot_days("us", before, after) == 2 and slot_days("cn", before, after) == 3
    assert slot_days("us", before, before) == slot_days("us", after, before) == 0


@pytest.mark.unit
def test_the_calendar_never_loads_the_package_or_its_env(tmp_path):
    """The orchestrator and the web UI ask ``closed_day``: importing
    ``tradingagents`` for it would load .env into their environment."""
    (tmp_path / ".env").write_text("TRADINGAGENTS_SLOT_TIME_US=01:23\n", encoding="utf-8")
    code = (
        "import os, sys\n"
        "from datetime import date\n"
        "before = dict(os.environ)\n"
        "from pipeline.common import closed_day\n"
        "from pipeline.price_tape import previous_session\n"
        "assert closed_day('us', date(2026, 12, 28)) is None\n"
        "assert closed_day('us', date(2026, 12, 25)) == 'a NYSE holiday'\n"
        "assert previous_session(date(2026, 12, 28), 'NVDA') == date(2026, 12, 24)\n"
        "assert dict(os.environ) == before\n"
        "print(sorted(m for m in sys.modules if m.split('.')[0] in ('tradingagents', 'pandas')))\n"
    )
    root = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRADINGAGENTS_")} | {"PYTHONPATH": str(root)}
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True,
                          timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"


@pytest.mark.unit
def test_a_closed_day_is_per_session():
    christmas = date(2026, 12, 25)
    assert closed_day("us", christmas) == "a NYSE holiday" and closed_day("cn", christmas) is None
    assert closed_day("us", date(2026, 12, 26)) == closed_day("cn", date(2026, 12, 26)) == "a weekend"
    assert closed_day("us", date(2026, 12, 28)) is None

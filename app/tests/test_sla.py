from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import sla

PARIS = ZoneInfo("Europe/Paris")
CAL = sla.Calendar.from_config("Europe/Paris", "08:00-18:00", "1-5", "2026-12-25")


def paris(*args):
    return datetime(*args, tzinfo=PARIS)


def test_add_inside_the_day():
    # Monday 7 Dec 2026, 10:00 + 2 h = 12:00
    assert CAL.add(paris(2026, 12, 7, 10, 0), 2 * 3600) == paris(2026, 12, 7, 12, 0)


def test_add_crosses_the_night():
    # Monday 17:00 + 2 h of business time = Tuesday 09:00
    assert CAL.add(paris(2026, 12, 7, 17, 0), 2 * 3600) == paris(2026, 12, 8, 9, 0)


def test_add_crosses_the_weekend():
    # Friday 11 Dec 17:30 + 1 h = Monday 14 Dec 08:30
    assert CAL.add(paris(2026, 12, 11, 17, 30), 3600) == paris(2026, 12, 14, 8, 30)


def test_ticket_opened_at_night_starts_at_opening():
    # Saturday 03:00 + 30 min = Monday 08:30
    assert CAL.add(paris(2026, 12, 12, 3, 0), 1800) == paris(2026, 12, 14, 8, 30)


def test_holiday_is_skipped():
    # Thursday 24 Dec 17:00 + 2 h: Friday 25 is a holiday -> Monday 28 at 09:00
    assert CAL.add(paris(2026, 12, 24, 17, 0), 2 * 3600) == paris(2026, 12, 28, 9, 0)


def test_between_is_the_inverse_of_add():
    start = paris(2026, 12, 10, 16, 20)
    for seconds in (60, 3600, 8 * 3600, 37 * 3600 + 120):
        assert CAL.between(start, CAL.add(start, seconds)) == pytest.approx(seconds)


def test_24x7():
    start = paris(2026, 12, 12, 3, 0)
    assert sla.ALWAYS.add(start, 4 * 3600) == start + timedelta(hours=4)
    assert sla.ALWAYS.between(start, start + timedelta(minutes=15)) == 900


def test_daylight_saving_time():
    # Clocks go back on Sunday 25 Oct 2026; Friday 17:00 + 2 h = Monday 09:00 local time
    assert CAL.add(paris(2026, 10, 23, 17, 0), 2 * 3600) == paris(2026, 10, 26, 9, 0)


def test_deadlines_and_pause():
    p2 = sla.Policy("P2", 60, 480, "business")
    opened = paris(2026, 12, 7, 9, 0)
    response, resolution = sla.deadlines(opened, p2, CAL)
    assert response == paris(2026, 12, 7, 10, 0)
    assert resolution == paris(2026, 12, 7, 17, 0)
    _, paused = sla.deadlines(opened, p2, CAL, paused_seconds=3 * 3600)
    assert paused == paris(2026, 12, 8, 10, 0)


@pytest.mark.parametrize("now, expected", [
    (paris(2026, 12, 7, 10, 0), sla.LEVEL_NONE),       # 1 h of 8 used
    (paris(2026, 12, 7, 15, 30), sla.LEVEL_WARNING),   # 6.5 h of 8 used (> 75 %)
    (paris(2026, 12, 7, 17, 30), sla.LEVEL_BREACHED),  # 30 min late
    (paris(2026, 12, 8, 12, 0), sla.LEVEL_CRITICAL),   # 5 business hours late (> 50 % of 8 h)
])
def test_levels(now, expected):
    due = paris(2026, 12, 7, 17, 0)
    assert sla.level(now, due, 480, CAL) == expected


def test_remaining_is_negative_when_late():
    due = paris(2026, 12, 7, 17, 0)
    assert sla.remaining_seconds(paris(2026, 12, 7, 16, 0), due, CAL) == 3600
    assert sla.remaining_seconds(paris(2026, 12, 8, 9, 0), due, CAL) == -2 * 3600


@pytest.mark.parametrize("hours, days", [("18:00-08:00", "1-5"), ("08:00-18:00", "0-4"), ("08:00-18:00", "")])
def test_bad_config(hours, days):
    with pytest.raises(ValueError):
        sla.Calendar.from_config("Europe/Paris", hours, days)

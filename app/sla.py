"""Service level agreements: business calendar, deadlines and escalation levels.

Pure Python (no database, no AWS): every function takes "now" as a parameter,
so the unit tests can travel in time and the SLA engine stays deterministic.

Vocabulary (ITIL):
  * response target   : time allowed before the first answer of an agent;
  * resolution target : time allowed before the ticket is resolved;
  * a "24x7" policy counts every second, a "business" policy only counts the
    opening hours of the service desk (e.g. Monday to Friday, 08:00 to 18:00);
  * while a ticket waits for the requester (waiting_on_customer), the
    resolution clock is paused: the deadline moves by the paused time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

UTC = ZoneInfo("UTC")

# Escalation levels, the same for the response and the resolution targets.
LEVEL_NONE = 0
LEVEL_WARNING = 1     # warn_ratio of the target consumed (default 75 %): the assignee is warned
LEVEL_BREACHED = 2    # deadline passed: functional escalation (group lead) + breach recorded
LEVEL_CRITICAL = 3    # deadline passed by half the target again: hierarchical escalation (managers)

LEVEL_NAMES = {LEVEL_NONE: "ok", LEVEL_WARNING: "at_risk", LEVEL_BREACHED: "breached", LEVEL_CRITICAL: "critical"}


@dataclass(frozen=True)
class Calendar:
    """Opening hours. always=True means 24x7 (every second counts)."""

    tz: ZoneInfo = UTC
    start: time = time(8, 0)
    end: time = time(18, 0)
    days: frozenset[int] = frozenset({0, 1, 2, 3, 4})   # Monday = 0
    holidays: frozenset[date] = field(default_factory=frozenset)
    always: bool = False

    @classmethod
    def from_config(cls, tz: str = "Europe/Paris", hours: str = "08:00-18:00", days: str = "1-5",
                    holidays: str = "") -> "Calendar":
        """Builds the business calendar from strings found in the ConfigMap.
        days uses ISO numbers (1 = Monday ... 7 = Sunday): "1-5" or "1,2,3,4,5,6"."""
        start_s, end_s = hours.split("-")
        start, end = time.fromisoformat(start_s.strip()), time.fromisoformat(end_s.strip())
        if end <= start:
            raise ValueError(f"business hours {hours!r}: end must be after start")
        iso_days: set[int] = set()
        for part in days.split(","):
            part = part.strip()
            if "-" in part:
                a, b = part.split("-")
                iso_days.update(range(int(a), int(b) + 1))
            elif part:
                iso_days.add(int(part))
        if not iso_days or not iso_days <= set(range(1, 8)):
            raise ValueError(f"business days {days!r}: use numbers 1 (Monday) to 7 (Sunday)")
        hol = frozenset(date.fromisoformat(h.strip()) for h in holidays.split(",") if h.strip())
        return cls(tz=ZoneInfo(tz), start=start, end=end, days=frozenset(d - 1 for d in iso_days), holidays=hol)

    # ------------------------------------------------------------------ helpers
    def _is_open_day(self, d: date) -> bool:
        return d.weekday() in self.days and d not in self.holidays

    def _window(self, d: date) -> tuple[datetime, datetime]:
        return (datetime.combine(d, self.start, tzinfo=self.tz), datetime.combine(d, self.end, tzinfo=self.tz))

    # ------------------------------------------------------------------ API
    def add(self, start: datetime, seconds: float) -> datetime:
        """The instant when `seconds` of service time have elapsed after `start`."""
        if seconds < 0:
            raise ValueError("seconds must be >= 0")
        if self.always:
            return start + timedelta(seconds=seconds)
        local = start.astimezone(self.tz)
        remaining = timedelta(seconds=seconds)
        day = local.date()
        for _ in range(3660):  # at most ten years of calendar: protects against a calendar without open day
            if self._is_open_day(day):
                w_start, w_end = self._window(day)
                begin = max(w_start, local)
                if begin < w_end:
                    available = w_end - begin
                    if remaining <= available:
                        return (begin + remaining).astimezone(UTC)
                    remaining -= available
            day += timedelta(days=1)
            local = datetime.combine(day, time(0, 0), tzinfo=self.tz)
        raise ValueError("calendar has no opening hours in the next ten years")

    def between(self, a: datetime, b: datetime) -> float:
        """Seconds of service time between a and b (0 if b <= a)."""
        if b <= a:
            return 0.0
        if self.always:
            return (b - a).total_seconds()
        la, lb = a.astimezone(self.tz), b.astimezone(self.tz)
        total = 0.0
        day = la.date()
        while day <= lb.date():
            if self._is_open_day(day):
                w_start, w_end = self._window(day)
                s, e = max(w_start, la), min(w_end, lb)
                if e > s:
                    total += (e - s).total_seconds()
            day += timedelta(days=1)
        return total


ALWAYS = Calendar(always=True)


@dataclass(frozen=True)
class Policy:
    priority: str
    response_minutes: int
    resolution_minutes: int
    calendar: str            # "24x7" or "business"
    warn_ratio: float = 0.75


def calendar_for(policy: Policy, business: Calendar) -> Calendar:
    return ALWAYS if policy.calendar == "24x7" else business


def deadlines(opened_at: datetime, policy: Policy, business: Calendar,
              paused_seconds: float = 0.0) -> tuple[datetime, datetime]:
    """(response_due, resolution_due) for a ticket opened at opened_at.
    paused_seconds (service time spent waiting for the requester) pushes the resolution deadline."""
    cal = calendar_for(policy, business)
    response_due = cal.add(opened_at, policy.response_minutes * 60)
    resolution_due = cal.add(opened_at, policy.resolution_minutes * 60 + paused_seconds)
    return response_due, resolution_due


def level(now: datetime, due: datetime, target_minutes: int, cal: Calendar, warn_ratio: float = 0.75) -> int:
    """Escalation level of one target at `now` (the target is not met yet)."""
    total = target_minutes * 60
    if now >= due:
        late = cal.between(due, now)
        return LEVEL_CRITICAL if late >= 0.5 * total else LEVEL_BREACHED
    remaining = cal.between(now, due)
    return LEVEL_WARNING if remaining <= (1 - warn_ratio) * total else LEVEL_NONE


def remaining_seconds(now: datetime, due: datetime, cal: Calendar) -> float:
    """Service time left before the deadline, negative when late."""
    return cal.between(now, due) if now < due else -cal.between(due, now)

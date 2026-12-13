"""Working-day calendar used by every date computation of the engine.

Business rule (configurable): a *working day* is a weekday listed in ``working_weekdays``
(ISO weekday numbers, Monday = 1 … Sunday = 7) that is not a holiday / plant closure day.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterable


@dataclass(frozen=True)
class WorkCalendar:
    """Immutable working-day calendar.

    Parameters
    ----------
    working_weekdays:
        ISO weekdays considered open (default Monday–Friday).
    holidays:
        Closure dates (public holidays, plant shutdown days).
    """

    working_weekdays: frozenset[int] = frozenset({1, 2, 3, 4, 5})
    holidays: frozenset[dt.date] = field(default_factory=frozenset)
    #: days worked although their weekday is not a working weekday (a Saturday of catch-up) ; a closure wins
    extra_open: frozenset[dt.date] = field(default_factory=frozenset)

    @classmethod
    def from_spec(cls, weekdays: Iterable[int] | str | None = None,
                  holidays: Iterable[dt.date | str] | None = None,
                  extra_open: Iterable[dt.date | str] | None = None) -> "WorkCalendar":
        """Build a calendar from loosely-typed specs (``"1,2,3,4,5"`` or ``[1, 2, 3]``)."""
        if weekdays is None:
            wd = {1, 2, 3, 4, 5}
        elif isinstance(weekdays, str):
            wd = {int(x) for x in weekdays.split(",") if x.strip()}
        else:
            wd = {int(x) for x in weekdays}
        if not wd:
            raise ValueError("A calendar needs at least one working weekday")
        hd = set()
        for h in holidays or ():
            hd.add(dt.date.fromisoformat(h) if isinstance(h, str) else h)
        xo = set()
        for h in extra_open or ():
            xo.add(dt.date.fromisoformat(h) if isinstance(h, str) else h)
        return cls(frozenset(wd), frozenset(hd), frozenset(xo))

    # ------------------------------------------------------------------ predicates
    def is_working_day(self, day: dt.date) -> bool:
        return (day.isoweekday() in self.working_weekdays or day in self.extra_open) and day not in self.holidays

    def is_open_weekday(self, day: dt.date, allowed_weekdays: frozenset[int] | None = None) -> bool:
        """Working day *and* (optionally) an allowed delivery weekday for a supplier."""
        if not self.is_working_day(day):
            return False
        return allowed_weekdays is None or day.isoweekday() in allowed_weekdays

    # ------------------------------------------------------------------ navigation
    def next_working_day(self, day: dt.date, inclusive: bool = True,
                         allowed_weekdays: frozenset[int] | None = None) -> dt.date:
        d = day if inclusive else day + dt.timedelta(days=1)
        for _ in range(0, 400):
            if self.is_open_weekday(d, allowed_weekdays):
                return d
            d += dt.timedelta(days=1)
        raise ValueError("No working day found within 400 days – check the calendar")

    def previous_working_day(self, day: dt.date, inclusive: bool = True,
                             allowed_weekdays: frozenset[int] | None = None) -> dt.date:
        d = day if inclusive else day - dt.timedelta(days=1)
        for _ in range(0, 400):
            if self.is_open_weekday(d, allowed_weekdays):
                return d
            d -= dt.timedelta(days=1)
        raise ValueError("No working day found within 400 days – check the calendar")

    def add_working_days(self, day: dt.date, n: int) -> dt.date:
        """Move ``n`` working days forward (``n`` may be negative).

        ``add_working_days(d, 0)`` returns ``d`` itself, even if it is a closure day.  Memoised:
        the proposal engine asks the same (day, lead time) pairs thousands of times.
        """
        if n == 0:
            return day
        return _add_working_days(self, day, n)

    def working_mask(self, start: dt.date, n: int):
        """``mask[i]`` = day ``start + i`` is a working day (memoised per window)."""
        return _working_mask(self, start, n)

    def working_days_between(self, start: dt.date, end: dt.date) -> int:
        """Number of working days in ``(start, end]`` (negative when ``end < start``)."""
        if end < start:
            return -self.working_days_between(end, start)
        return _working_days_between(self, start, end)

    def open_days_in_week(self, monday: dt.date) -> list[dt.date]:
        return [monday + dt.timedelta(days=i) for i in range(7) if self.is_working_day(monday + dt.timedelta(days=i))]


@lru_cache(maxsize=200_000)
def _add_working_days(cal: WorkCalendar, day: dt.date, n: int) -> dt.date:
    step = 1 if n > 0 else -1
    remaining = abs(n)
    d = day
    while remaining > 0:
        d += dt.timedelta(days=step)
        if cal.is_working_day(d):
            remaining -= 1
    return d


@lru_cache(maxsize=100_000)
def _working_days_between(cal: WorkCalendar, start: dt.date, end: dt.date) -> int:
    """Memoised : the exception queue and the OTD ask the same pairs for every line, some of them years apart."""
    n = 0
    d = start
    while d < end:
        d += dt.timedelta(days=1)
        if cal.is_working_day(d):
            n += 1
    return n


@lru_cache(maxsize=64)
def _working_mask(cal: WorkCalendar, start: dt.date, n: int):
    import numpy as np
    return np.fromiter((cal.is_working_day(start + dt.timedelta(days=i)) for i in range(n)), dtype=bool, count=n)


def iso_week_monday(day: dt.date) -> dt.date:
    """Monday of the ISO week containing ``day``."""
    return day - dt.timedelta(days=day.isoweekday() - 1)


def iso_week_label(day: dt.date) -> str:
    y, w, _ = day.isocalendar()
    return f"{y}-W{w:02d}"


@lru_cache(maxsize=8)
def default_calendar() -> WorkCalendar:
    return WorkCalendar()

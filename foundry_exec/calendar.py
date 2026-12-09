"""Session calendars for the reconciliation guard."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import date, time

from foundry_exec.core.recon import ET, SessionCalendar

REGULAR_CLOSE = time(16, 0)


class _WeekdayCloses(Mapping[date, time]):
    """16:00 ET on every weekday, minus any dates you mark as holidays."""

    def __init__(self, holidays: frozenset[date], early: Mapping[date, time]) -> None:
        self._holidays = holidays
        self._early = dict(early)

    def __getitem__(self, day: date) -> time:
        if day.weekday() >= 5 or day in self._holidays:
            raise KeyError(day)
        return self._early.get(day, REGULAR_CLOSE)

    def __iter__(self) -> Iterator[date]:  # pragma: no cover - not enumerable
        return iter(())

    def __len__(self) -> int:  # pragma: no cover
        return 0


def us_equities(
    holidays: frozenset[date] = frozenset(), early_closes: Mapping[date, time] | None = None
) -> SessionCalendar:
    """US regular sessions: weekdays, 16:00 ET. Pass exchange holidays and 13:00 early
    closes yourself; this package does not ship a holiday table that could go stale."""

    return SessionCalendar(_WeekdayCloses(holidays, early_closes or {}), ET)


def is_trading_day(calendar: SessionCalendar, day: date) -> bool:
    return calendar.closes.get(day) is not None


__all__ = ["is_trading_day", "us_equities"]

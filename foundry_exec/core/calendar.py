"""US equities session calendar: weekdays, 09:30 to 16:00 New York time.

No holiday table ships with the package, because one that goes stale silently is worse
than none: pass exchange holidays and early closes yourself.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from types import MappingProxyType
from zoneinfo import ZoneInfo

from foundry_exec.core.types import require_aware

ET = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)


@dataclass(frozen=True)
class SessionCalendar:
    """Which dates trade and when each session closes.

    A date that is a holiday or a weekend is not a session. A claim or order for a date
    that is not a session counts as closed once that date has passed in ``tz``, so no
    claim can stay live forever.
    """

    holidays: frozenset[date] = frozenset()
    early_closes: Mapping[date, time] = field(default_factory=dict)
    tz: ZoneInfo = ET
    open_time: time = REGULAR_OPEN
    close_time: time = REGULAR_CLOSE

    def __post_init__(self) -> None:
        object.__setattr__(self, "holidays", frozenset(self.holidays))
        object.__setattr__(self, "early_closes", MappingProxyType(dict(self.early_closes)))

    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays

    def close_of(self, day: date) -> time | None:
        """The close time of ``day``'s session, or None when ``day`` does not trade."""

        if not self.is_trading_day(day):
            return None
        return self.early_closes.get(day, self.close_time)

    def session_for(self, now: datetime) -> date:
        """The calendar date of ``now`` in the exchange time zone."""

        return require_aware(now, "now").astimezone(self.tz).date()

    def is_open(self, now: datetime) -> bool:
        local = require_aware(now, "now").astimezone(self.tz)
        close = self.close_of(local.date())
        return close is not None and self.open_time <= local.time() < close

    def is_closed(self, session: date, now: datetime) -> bool:
        """True once ``session`` can no longer trade: after its close, or (for a date
        that is not a session) once that date has passed."""

        local = require_aware(now, "now").astimezone(self.tz)
        close = self.close_of(session)
        if close is None:
            return local.date() > session
        return local >= datetime.combine(session, close, self.tz)

    def next_trading_day(self, day: date) -> date:
        candidate = day + timedelta(days=1)
        for _ in range(366):
            if self.is_trading_day(candidate):
                return candidate
            candidate += timedelta(days=1)
        raise ValueError("no trading day within a year")


def us_equities(
    holidays: Iterable[date] = (), early_closes: Mapping[date, time] | None = None
) -> SessionCalendar:
    """US regular sessions. Pass exchange holidays, and early closes (usually 13:00)."""

    return SessionCalendar(frozenset(holidays), dict(early_closes or {}))


__all__ = [
    "EARLY_CLOSE",
    "ET",
    "REGULAR_CLOSE",
    "REGULAR_OPEN",
    "SessionCalendar",
    "us_equities",
]

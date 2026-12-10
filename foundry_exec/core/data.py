"""Daily market data for strategies, standard library only.

``MarketData`` is the protocol: ``bars(symbol, end, count)`` returns up to ``count``
daily bars dated strictly before ``end``, oldest first. ``StrategyContext.history`` asks
with ``end`` set to the session and filters again, so a data source that leaks today's
bar still cannot hand it to a strategy.

``InMemoryMarketData`` accepts the shapes people already have:

* ``{symbol: {date: close}}``
* ``{symbol: [Bar(date, close), ...]}`` or any objects with ``.date`` and ``.close``
* ``{symbol: [(date, close), ...]}``

pandas and polars loaders live in ``foundry_exec.loaders`` (optional extras).
"""

from __future__ import annotations

import csv
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Protocol, runtime_checkable


@dataclass(frozen=True, slots=True, order=True)
class Bar:
    date: date
    close: float

    def __post_init__(self) -> None:
        if not isinstance(self.date, date):
            raise ValueError("bar date must be a datetime.date")
        close = float(self.close)
        if not math.isfinite(close):
            raise ValueError("bar close must be finite")
        object.__setattr__(self, "close", close)


@runtime_checkable
class MarketData(Protocol):
    def bars(self, symbol: str, end: date, count: int) -> Sequence[Bar]:
        """Up to ``count`` daily bars strictly before ``end``, oldest first."""
        ...


def _to_bar(item: object) -> Bar:
    if isinstance(item, Bar):
        return item
    if isinstance(item, tuple) and len(item) == 2:
        day, close = item
        return Bar(_as_date(day), float(close))
    day, close = getattr(item, "date", None), getattr(item, "close", None)
    if day is None or close is None:
        raise ValueError(f"cannot read a bar from {item!r}: need .date and .close")
    return Bar(_as_date(day), float(close))


def _as_date(value: object) -> date:
    # datetime is a subclass of date: keep only the calendar date.
    if hasattr(value, "date") and callable(value.date):
        value = value.date()
    if not isinstance(value, date):
        raise ValueError(f"bar date {value!r} is not a date")
    return date(value.year, value.month, value.day)


class InMemoryMarketData:
    """Daily closes held in memory. See the module docstring for accepted shapes."""

    def __init__(self, data: Mapping[str, object] | None = None) -> None:
        self._series: dict[str, tuple[Bar, ...]] = {}
        for symbol, series in (data or {}).items():
            self.set_series(symbol, series)

    def set_series(self, symbol: str, series: object) -> None:
        """Replace one symbol's bars (any accepted shape)."""

        if isinstance(series, Mapping):
            bars = [Bar(_as_date(d), float(c)) for d, c in series.items()]
        elif isinstance(series, Sequence) and not isinstance(series, str | bytes):
            bars = [_to_bar(item) for item in series]
        else:
            raise ValueError(f"{symbol}: series must be a mapping or a sequence of bars")
        by_day = {bar.date: bar for bar in bars}  # a later duplicate date wins
        self._series[symbol] = tuple(sorted(by_day.values()))

    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted(self._series))

    def bars(self, symbol: str, end: date, count: int) -> Sequence[Bar]:
        if count < 1:
            return ()
        series = [bar for bar in self._series.get(symbol, ()) if bar.date < end]
        return tuple(series[-count:])


def load_csv(path: str | Path) -> InMemoryMarketData:
    """Load ``date,symbol,close`` rows (ISO dates; extra columns ignored)."""

    series: dict[str, list[Bar]] = {}
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            symbol = row["symbol"].strip().upper()
            series.setdefault(symbol, []).append(
                Bar(date.fromisoformat(row["date"].strip()), float(row["close"]))
            )
    return InMemoryMarketData(series)


__all__ = ["Bar", "InMemoryMarketData", "MarketData", "load_csv"]

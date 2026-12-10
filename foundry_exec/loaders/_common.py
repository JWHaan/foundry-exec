"""Shared helpers for the optional dataframe loaders. Standard library only."""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import date, datetime

from foundry_exec._extras import MissingExtraError, require
from foundry_exec.core.data import InMemoryMarketData


def as_date(value: object) -> date:
    """A calendar date from a date, datetime, pandas Timestamp or ISO string."""

    if isinstance(value, str):
        return date.fromisoformat(value.strip()[:10])
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    to_pydatetime = getattr(value, "to_pydatetime", None)
    if callable(to_pydatetime):
        converted = to_pydatetime()
        if isinstance(converted, datetime):
            return converted.date()
    raise ValueError(f"cannot read a date from {value!r}")


def as_close(value: object) -> float | None:
    """A finite close, or None for a missing value (NaN, None, NaT)."""

    if value is None:
        return None
    try:
        close = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"close {value!r} is not a number") from exc
    return close if math.isfinite(close) else None


def build(rows: Iterable[tuple[object, object, object]]) -> InMemoryMarketData:
    """``InMemoryMarketData`` from ``(date, symbol, close)`` rows; missing closes skipped.

    A (date, symbol) pair seen twice is an error: silently picking one would hide a bad
    join upstream.
    """

    series: dict[str, dict[date, float]] = {}
    for raw_day, raw_symbol, raw_close in rows:
        close = as_close(raw_close)
        if close is None:
            continue
        symbol = str(raw_symbol).strip().upper()
        if not symbol:
            raise ValueError("empty symbol")
        day = as_date(raw_day)
        bars = series.setdefault(symbol, {})
        if day in bars:
            raise ValueError(f"duplicate bar for {symbol} on {day.isoformat()}")
        bars[day] = close
    return InMemoryMarketData(series)


__all__ = ["MissingExtraError", "as_close", "as_date", "build", "require"]

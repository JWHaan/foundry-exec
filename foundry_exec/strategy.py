"""Bring your own strategy.

A strategy is any object with a ``name`` and a ``target_weights`` method. It says what
the book *should* hold, as signed weights of book value (``0.05`` is 5% long, ``-0.03``
is 3% short). It never sizes orders, never sees the broker and never sends anything:
the engine turns weights into orders and decides whether each one may go.

.. code-block:: python

    class Momentum:
        name = "momentum-v1"
        universe = ("AAPL", "MSFT", "NVDA")

        def target_weights(self, ctx: StrategyContext) -> dict[str, float]:
            return {s: 0.04 for s in self.universe if ctx.history(s, 20)[-1] > ...}

If ``target_weights`` raises, or returns anything malformed, the session places no
orders. A strategy bug can stop trading; it can never trade past the limits.
"""

from __future__ import annotations

import csv
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,14}$")
MAX_ABS_WEIGHT = 1.0


class StrategyError(ValueError):
    """The strategy's output was rejected. The session places no orders."""


@dataclass(frozen=True, slots=True)
class StrategyContext:
    """Everything a strategy may look at. Read-only."""

    session: date
    now: datetime
    book_value: float
    positions: Mapping[str, float]  # signed shares
    prices: Mapping[str, float]  # reference prices (quote mids) for the universe
    _history: Callable[[str, int], Sequence[float]] = field(repr=False)

    def history(self, symbol: str, bars: int) -> Sequence[float]:
        """The last ``bars`` daily closes for ``symbol``, oldest first, up to yesterday."""

        if bars < 1:
            raise ValueError("bars must be at least 1")
        return tuple(self._history(symbol, bars))

    def weight(self, symbol: str) -> float:
        """The current weight of ``symbol`` in the book, at reference prices."""

        price = self.prices.get(symbol, 0.0)
        return self.positions.get(symbol, 0.0) * price / self.book_value if self.book_value else 0.0


@runtime_checkable
class Strategy(Protocol):
    name: str
    #: Symbols the strategy may trade. The engine fetches quotes for these plus anything
    #: already held, so a strategy can always exit a name it dropped.
    universe: Sequence[str]

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]: ...


def validate_targets(raw: object, universe: Iterable[str]) -> dict[str, float]:
    """Return clean targets, or raise ``StrategyError``. Never repairs bad output."""

    if not isinstance(raw, Mapping):
        raise StrategyError(f"target_weights must return a mapping, got {type(raw).__name__}")
    allowed = set(universe)
    clean: dict[str, float] = {}
    for symbol, weight in raw.items():
        if not isinstance(symbol, str) or not SYMBOL.match(symbol):
            raise StrategyError(f"bad symbol {symbol!r}")
        if symbol not in allowed:
            raise StrategyError(f"{symbol} is not in the strategy's universe")
        if isinstance(weight, bool) or not isinstance(weight, int | float):
            raise StrategyError(f"{symbol}: weight must be a number")
        if not math.isfinite(weight) or abs(weight) > MAX_ABS_WEIGHT:
            raise StrategyError(f"{symbol}: weight must be finite and within ±{MAX_ABS_WEIGHT}")
        clean[symbol] = float(weight)
    return clean


# ----------------------------------------------------------------------- market data


class MarketData(Protocol):
    def closes(self, symbol: str, end: date, bars: int) -> Sequence[float]:
        """Up to ``bars`` daily closes strictly before ``end``, oldest first."""
        ...


@dataclass
class InMemoryMarketData:
    """Daily closes held in memory: ``{symbol: [(date, close), ...]}``."""

    bars: Mapping[str, Sequence[tuple[date, float]]]

    def closes(self, symbol: str, end: date, bars: int) -> Sequence[float]:
        series = [c for d, c in sorted(self.bars.get(symbol, ())) if d < end]
        return series[-bars:]


def load_csv(path: str | Path) -> InMemoryMarketData:
    """Load ``date,symbol,close`` rows (ISO dates) into memory."""

    bars: dict[str, list[tuple[date, float]]] = {}
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            bars.setdefault(row["symbol"].strip().upper(), []).append(
                (date.fromisoformat(row["date"].strip()), float(row["close"]))
            )
    return InMemoryMarketData(bars)


__all__ = [
    "InMemoryMarketData",
    "MarketData",
    "Strategy",
    "StrategyContext",
    "StrategyError",
    "load_csv",
    "validate_targets",
]

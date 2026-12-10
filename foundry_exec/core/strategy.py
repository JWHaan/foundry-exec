"""Bring your own strategy.

A strategy is any object with a ``name``, a ``universe`` and a ``target_weights`` method.
It says what the book *should* hold, as signed weights of book value (``0.05`` is 5%
long, ``-0.03`` is 3% short). It never sizes orders, never sees the broker and never
sends anything: the engine turns weights into orders and decides whether each may go.

.. code-block:: python

    class Momentum:
        name = "momentum-v1"
        universe = ("AAPL", "MSFT", "NVDA")

        def target_weights(self, ctx: StrategyContext) -> dict[str, float]:
            return {s: 0.04 for s in self.universe if rising(ctx.history(s, 20))}

Targets are complete: a name you hold that is absent from the targets has target 0 and
is sold (or bought back) to flat. If ``target_weights`` raises, or returns anything
malformed, the session places no orders and nothing halts. A strategy bug can stop
trading; it can never trade past the limits, and it can never widen the tradable
universe.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from foundry_exec.core.data import Bar
from foundry_exec.core.types import Quote, require_aware

#: Upper-case tickers, optionally with a class suffix (``BF.B``, ``BRK-B``).
SYMBOL = re.compile(r"^[A-Z][A-Z0-9]{0,9}([.\-][A-Z0-9]{1,4})?$")
MAX_ABS_WEIGHT = 1.0


class StrategyError(ValueError):
    """The strategy's output was rejected. The session places no orders."""


def _frozen_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    return MappingProxyType(dict(value))


@dataclass(frozen=True, slots=True)
class StrategyContext:
    """Everything a strategy may look at. Read-only: mappings are proxies, history is
    a tuple, and nothing here can reach the broker, the claim store or the gate.

    ``prices`` are reference prices (quote mids) for tradable symbols with a fresh
    quote. ``positions`` are signed whole shares held at the broker.
    """

    session: date
    now: datetime
    book_value: float
    positions: Mapping[str, int]
    prices: Mapping[str, float]
    quotes: Mapping[str, Quote]
    universe: tuple[str, ...] = ()
    _bars: Callable[[str, int], Sequence[Bar]] = field(
        default=lambda symbol, count: (), repr=False, compare=False
    )

    def __post_init__(self) -> None:
        require_aware(self.now, "now")
        object.__setattr__(self, "positions", _frozen_mapping(self.positions))
        object.__setattr__(self, "prices", _frozen_mapping(self.prices))
        object.__setattr__(self, "quotes", _frozen_mapping(self.quotes))
        object.__setattr__(self, "universe", tuple(self.universe))

    def history(self, symbol: str, bars: int) -> tuple[float, ...]:
        """Up to ``bars`` daily closes for ``symbol``, oldest first, all dated strictly
        before this session. Never includes today's bar, whatever the data source does."""

        if type(bars) is not int or bars < 1:
            raise ValueError("bars must be a positive int")
        rows = [bar for bar in self._bars(symbol, bars) if bar.date < self.session]
        rows.sort(key=lambda bar: bar.date)
        return tuple(float(bar.close) for bar in rows[-bars:])

    def weight(self, symbol: str) -> float:
        """The current weight of ``symbol`` in the book, at reference prices."""

        if not self.book_value:
            return 0.0
        return self.positions.get(symbol, 0) * self.prices.get(symbol, 0.0) / self.book_value


@runtime_checkable
class Strategy(Protocol):
    @property
    def name(self) -> str:
        """A stable name; it is part of every intent id."""
        ...

    @property
    def universe(self) -> Sequence[str]:
        """Symbols the strategy may trade. Anything already held at the broker is also
        tradable, so a strategy can always exit a name it dropped; nothing else is."""
        ...

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]: ...


def validate_targets(raw: object, tradable: Iterable[str]) -> dict[str, float]:
    """Return clean targets, or raise ``StrategyError``. Never repairs bad output.

    ``tradable`` is the configured universe plus symbols held at the broker. A target
    for anything else rejects the whole output: the strategy cannot widen the universe.
    """

    if not isinstance(raw, Mapping):
        raise StrategyError(f"target_weights must return a mapping, got {type(raw).__name__}")
    allowed = frozenset(tradable)
    clean: dict[str, float] = {}
    for symbol, weight in raw.items():
        if not isinstance(symbol, str) or not SYMBOL.match(symbol):
            raise StrategyError(f"bad symbol {symbol!r}")
        if symbol not in allowed:
            raise StrategyError(f"{symbol} is outside the tradable universe")
        if isinstance(weight, bool) or not isinstance(weight, int | float):
            raise StrategyError(f"{symbol}: weight must be a number")
        if not math.isfinite(weight) or abs(weight) > MAX_ABS_WEIGHT:
            raise StrategyError(f"{symbol}: weight must be finite and within ±{MAX_ABS_WEIGHT}")
        clean[symbol] = float(weight)
    return clean


__all__ = [
    "MAX_ABS_WEIGHT",
    "SYMBOL",
    "Strategy",
    "StrategyContext",
    "StrategyError",
    "validate_targets",
]

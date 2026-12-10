"""Example strategies. Copy one, change ``target_weights``, run it.

Both only *describe* the book they want. The engine sizes, limits, prices, claims,
sends and reconciles.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from foundry_exec.core.strategy import StrategyContext


@dataclass
class EqualWeight:
    """Hold every name in the universe at the same weight."""

    universe: Sequence[str] = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL")
    weight: float = 0.04
    name: str = "equal-weight"

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]:
        return {symbol: self.weight for symbol in self.universe}


@dataclass
class SmaTrend:
    """Long a name while its last close is above its simple moving average; else flat."""

    universe: Sequence[str] = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META")
    lookback: int = 20
    weight: float = 0.04
    name: str = "sma-trend"

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]:
        targets: dict[str, float] = {}
        for symbol in self.universe:
            closes = ctx.history(symbol, self.lookback)
            if len(closes) < self.lookback:
                continue  # not enough history: stay flat rather than guess
            if closes[-1] > sum(closes) / len(closes):
                targets[symbol] = self.weight
        return targets


__all__ = ["EqualWeight", "SmaTrend"]

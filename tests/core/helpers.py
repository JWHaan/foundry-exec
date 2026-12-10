"""Shared builders for core unit tests."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from foundry_exec.core.calendar import ET
from foundry_exec.core.engine import Engine, open_state_folder
from foundry_exec.core.simulated import ManualClock, SimulatedBroker
from foundry_exec.core.strategy import StrategyContext

MON = date(2026, 12, 7)
PRICES = {"AAA": 50, "BBB": 120, "CCC": 80}


def at(day: date, hour: int = 10, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), ET)


class Fixed:
    """A strategy returning fixed targets (or raising, if given an exception)."""

    name = "fixed"
    universe: tuple[str, ...] = ("AAA", "BBB", "CCC")

    def __init__(self, targets: object = None) -> None:
        self.targets = {"AAA": 0.04, "BBB": 0.04, "CCC": 0.03} if targets is None else targets
        self.seen: list[StrategyContext] = []

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]:
        self.seen.append(ctx)
        if isinstance(self.targets, Exception):
            raise self.targets
        return self.targets  # type: ignore[return-value]


def make(
    tmp_path: Path, strategy: Any = None, *, fee: str = "0.99", **kw: Any
) -> tuple[Engine, SimulatedBroker, ManualClock]:
    clock = ManualClock(at(MON))
    broker = SimulatedBroker(
        account_id="acc-1", prices=dict(PRICES), clock=clock, fee_per_order=fee
    )
    claims, state = open_state_folder(tmp_path / "state", clock=clock)
    engine = Engine(strategy or Fixed(), broker, claims, state, clock=clock, **kw)
    engine.initialise()
    return engine, broker, clock

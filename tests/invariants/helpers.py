"""A small simulated world for the invariant and incident tests: the real engine, gate,
reconciliation and SQLite stores against ``SimulatedBroker``. No network, no keys."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from foundry_exec.core.calendar import ET
from foundry_exec.core.claims import SQLiteClaimStore
from foundry_exec.core.engine import Engine, open_state_folder
from foundry_exec.core.simulated import ManualClock, SimulatedBroker
from foundry_exec.core.store import EngineState
from foundry_exec.core.strategy import StrategyContext

#: Monday 7 December 2026, a regular session.
MON = date(2026, 12, 7)
TUE = date(2026, 12, 8)
PRICES: dict[str, object] = {"AAA": 50, "BBB": 120, "CCC": 80}
#: The default targets size to 80 AAA, 33 BBB and 37 CCC on a 100,000 book.
TARGETS = {"AAA": 0.04, "BBB": 0.04, "CCC": 0.03}


def at(day: date, hour: int = 10, minute: int = 0, second: int = 0) -> datetime:
    """``day`` at ``hour:minute`` New York time."""

    return datetime.combine(day, time(hour, minute, second), ET)


class Targets:
    """A strategy with fixed targets, or a callable computing them, or an exception to
    raise. Records every context it is shown."""

    name = "invariants"

    def __init__(
        self,
        targets: object = None,
        universe: tuple[str, ...] = ("AAA", "BBB", "CCC"),
    ) -> None:
        self.targets: object = dict(TARGETS) if targets is None else targets
        self.universe = universe
        self.seen: list[StrategyContext] = []

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]:
        self.seen.append(ctx)
        if isinstance(self.targets, BaseException):
            raise self.targets
        if callable(self.targets):
            result: Mapping[str, float] = self.targets(ctx)
            return result
        return self.targets  # type: ignore[return-value]


@dataclass
class World:
    engine: Engine
    broker: SimulatedBroker
    clock: ManualClock
    folder: Path

    @property
    def claims(self) -> SQLiteClaimStore:
        store = self.engine.claims
        assert isinstance(store, SQLiteClaimStore)
        return store

    @property
    def state(self) -> EngineState:
        return self.engine.state

    def kinds(self) -> list[str]:
        return [event.kind for event in self.state.events()]

    def restart(self, **engine_kw: Any) -> Engine:
        """A new engine on the same state folder, as after a process restart."""

        claims, state = open_state_folder(self.folder, clock=self.clock)
        self.engine = Engine(
            self.engine.strategy,
            self.broker,
            claims,
            state,
            data=self.engine.data,
            limits=self.engine.limits,
            judge=self.engine.judge,
            auditor=self.engine.auditor,
            calendar=self.engine.calendar,
            clock=self.clock,
            **engine_kw,
        )
        return self.engine


def world(
    tmp_path: Path,
    strategy: object = None,
    *,
    prices: Mapping[str, object] | None = None,
    cash: object = Decimal("100000"),
    fee: object = Decimal("0"),
    financing: object = Decimal("0"),
    positions: Mapping[str, object] | None = None,
    start: datetime | None = None,
    setup: Callable[[SimulatedBroker], None] | None = None,
    **engine_kw: Any,
) -> World:
    """An initialised engine on a fresh state folder and simulated account."""

    clock = ManualClock(start or at(MON))
    broker = SimulatedBroker(
        account_id="sim-acct",
        cash=cash,
        prices=dict(prices or PRICES),
        clock=clock,
        seed=7,
        fee_per_order=fee,
        financing_rate=financing,
    )
    for symbol, quantity in (positions or {}).items():
        broker.positions[symbol] = Decimal(str(quantity))
    if setup is not None:
        setup(broker)
    folder = tmp_path / "state"
    claims, state = open_state_folder(folder, clock=clock)
    engine = Engine(
        strategy if strategy is not None else Targets(),  # type: ignore[arg-type]
        broker,
        claims,
        state,
        clock=clock,
        **engine_kw,
    )
    engine.initialise()
    return World(engine, broker, clock, folder)

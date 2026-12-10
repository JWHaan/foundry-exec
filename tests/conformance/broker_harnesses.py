"""Broker conformance harnesses: each adapter wired to a backend the suite can drive.

* ``SimulatedHarness``: ``SimulatedBroker`` itself (the simulator is its own backend).
* ``AlpacaHarness``: ``AlpacaPaperBroker`` over the in-process fake v2 server.
* ``MoomooHarness``: ``MoomooPaperBroker`` over the fake MCP tool surface.

No network: every backend is in memory.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from foundry_exec.adapters.alpaca import AlpacaPaperBroker
from foundry_exec.adapters.moomoo import MoomooPaperBroker
from foundry_exec.core.broker import Broker
from foundry_exec.core.calendar import ET
from foundry_exec.core.simulated import ManualClock, SimulatedBroker
from foundry_exec.core.types import Side
from tests.fakes.fake_alpaca import LOST_REPLY_KINDS as ALPACA_LOST
from tests.fakes.fake_alpaca import FakeAlpaca
from tests.fakes.fake_moomoo import LOST_REPLY_KINDS as MOOMOO_LOST
from tests.fakes.fake_moomoo import MYSTERY, FakeMoomoo

DAY = date(2026, 12, 7)  # a Monday
SPREAD = Decimal("0.02")


def _clock() -> ManualClock:
    return ManualClock(datetime.combine(DAY, time(10, 0), ET))


class SimulatedHarness:
    """Drives ``SimulatedBroker`` through its public fault and test controls only."""

    def __init__(self) -> None:
        self.clock = _clock()
        self.sim = SimulatedBroker(
            cash=Decimal("100000"), prices={"AAA": 50, "BBB": 120}, clock=self.clock, seed=7
        )

    @property
    def broker(self) -> Broker:
        return self.sim

    @property
    def session(self) -> date:
        return DAY

    @property
    def symbols(self) -> tuple[str, str]:
        return ("AAA", "BBB")

    @property
    def unknown_symbol(self) -> str:
        return "ZZZZ"

    @property
    def unclear_reply_kinds(self) -> Sequence[str]:
        return ("lost_reply", "timeout")

    def now(self) -> datetime:
        return self.clock()

    def set_price(self, symbol: str, price: Decimal) -> None:
        self.sim.set_prices({symbol: price})

    def age_quote(self, symbol: str, age: timedelta) -> None:
        self.sim.stale_quotes(symbol, age)

    def fill(self, order_id: str, qty: Decimal | None = None) -> None:
        self.sim.fill(order_id, qty)

    def lose_next_reply(self, kind: str, intent_id: str) -> None:
        self.sim.lose_reply_on(nth=1, raise_timeout=kind == "timeout")

    def refuse_next(self, intent_id: str) -> None:
        self.sim.refuse(intent_id=intent_id)

    def reject(self, order_id: str) -> None:
        self.sim.reject(order_id)

    def foreign_order(self, symbol: str, qty: int) -> str:
        return self.sim.rogue_order(symbol, qty, Side.BUY)

    def set_unknown_status(self, order_id: str) -> None:
        tag = next(o.client_tag for o in self.sim.snapshot(DAY).orders if o.order_id == order_id)
        self.sim.unknown_status(tag, "mystery_status")

    def fail_next_read(self) -> None:
        self.sim.fail_reads(1)

    def place_requests(self) -> int:
        return len(self.sim.place_calls)

    def cancel_requests(self) -> int:
        return len(self.sim.cancel_calls)


class AlpacaHarness:
    def __init__(self) -> None:
        self.clock = _clock()
        self.server = FakeAlpaca(self.clock, key="PKTEST000", secret="test-secret")
        self.adapter = AlpacaPaperBroker(
            "PKTEST000", "test-secret", transport=self.server, clock=self.clock
        )

    @property
    def broker(self) -> Broker:
        return self.adapter

    @property
    def session(self) -> date:
        return DAY

    @property
    def symbols(self) -> tuple[str, str]:
        return ("AAA", "BBB")

    @property
    def unknown_symbol(self) -> str:
        return "ZZZZ"

    @property
    def unclear_reply_kinds(self) -> Sequence[str]:
        return ALPACA_LOST

    def now(self) -> datetime:
        return self.clock()

    def set_price(self, symbol: str, price: Decimal) -> None:
        self.server.quotes[symbol] = (price - SPREAD, price + SPREAD)

    def age_quote(self, symbol: str, age: timedelta) -> None:
        self.server.quote_age[symbol] = age

    def fill(self, order_id: str, qty: Decimal | None = None) -> None:
        self.server.fill(order_id, qty)

    def lose_next_reply(self, kind: str, intent_id: str) -> None:
        self.server.lose_next = kind

    def refuse_next(self, intent_id: str) -> None:
        self.server.refuse_next = True

    def reject(self, order_id: str) -> None:
        self.server.reject(order_id)

    def foreign_order(self, symbol: str, qty: int) -> str:
        return self.server.foreign_order(symbol, qty)

    def set_unknown_status(self, order_id: str) -> None:
        self.server.set_status(order_id, "mystery_new_status")

    def fail_next_read(self) -> None:
        self.server.fail_next_get = True

    def place_requests(self) -> int:
        return self.server.post_requests()

    def cancel_requests(self) -> int:
        return self.server.delete_requests()


class MoomooHarness:
    def __init__(self) -> None:
        self.clock = _clock()
        self.mcp = FakeMoomoo(
            acc_id="paper-001",
            clock=self.clock,
            cash=Decimal("100000"),
            quotes={
                "AAA": (Decimal("49.98"), Decimal("50.02")),
                "BBB": (Decimal("119.95"), Decimal("120.05")),
            },
        )
        self.adapter = MoomooPaperBroker.from_call_tool(
            self.mcp, acc_id="paper-001", clock=self.clock, sleep=lambda _: None
        )

    @property
    def broker(self) -> Broker:
        return self.adapter

    @property
    def session(self) -> date:
        return DAY

    @property
    def symbols(self) -> tuple[str, str]:
        return ("AAA", "BBB")

    @property
    def unknown_symbol(self) -> str:
        return "ZZZZ"

    @property
    def unclear_reply_kinds(self) -> Sequence[str]:
        return MOOMOO_LOST

    def now(self) -> datetime:
        return self.clock()

    def set_price(self, symbol: str, price: Decimal) -> None:
        self.mcp.quotes[symbol] = (price - SPREAD, price + SPREAD)

    def age_quote(self, symbol: str, age: timedelta) -> None:
        self.mcp.quote_age[symbol] = age

    def fill(self, order_id: str, qty: Decimal | None = None) -> None:
        self.mcp.fill(order_id, qty)

    def lose_next_reply(self, kind: str, intent_id: str) -> None:
        self.mcp.lose_next = kind

    def refuse_next(self, intent_id: str) -> None:
        self.mcp.refuse_next = True

    def reject(self, order_id: str) -> None:
        self.mcp.reject(order_id)

    def foreign_order(self, symbol: str, qty: int) -> str:
        return self.mcp.inject_order(symbol, qty)

    def set_unknown_status(self, order_id: str) -> None:
        self.mcp.set_status(order_id, MYSTERY)

    def fail_next_read(self) -> None:
        self.mcp.fail_next_read = True

    def place_requests(self) -> int:
        return self.mcp.tool_calls("sim_trade_input_order")

    def cancel_requests(self) -> int:
        return self.mcp.tool_calls("sim_trade_cancel_order")


HARNESSES = {
    "simulated": SimulatedHarness,
    "alpaca": AlpacaHarness,
    "moomoo": MoomooHarness,
}

__all__ = ["DAY", "HARNESSES", "AlpacaHarness", "MoomooHarness", "SimulatedHarness"]

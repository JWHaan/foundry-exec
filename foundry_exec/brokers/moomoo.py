"""Moomoo paper trading over MCP, behind the generic ``Broker`` interface.

Wraps the kit's ``MoomooPaperAdapter`` (positions, cash, order history and placement
over the Moomoo MCP paper tools). Moomoo's quote tool shapes were not verified for
this kit, so you pass ``quote_source``: any callable returning ``{symbol: Quote}``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date

from foundry_exec.core.moomoo_adapter import MoomooPaperAdapter
from foundry_exec.core.recon import BrokerState
from foundry_exec.core.gate import PricedOrder, Quote, Status, SubmitResult


@dataclass
class MoomooBroker:
    adapter: MoomooPaperAdapter
    quote_source: Callable[[Iterable[str]], Mapping[str, Quote]]
    market: int = 100
    account_id: str = field(default="", init=False)

    def __post_init__(self) -> None:
        self.adapter.verify_account()
        self.account_id = self.adapter.acc_id

    def snapshot(self, session: date) -> BrokerState:
        return self.adapter.snapshot(session)

    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]:
        return self.quote_source(symbols)

    def place(self, order: PricedOrder) -> SubmitResult:
        result = self.adapter.place_limit_order(order.arguments(self.account_id, self.market))
        return SubmitResult(Status(result.status), result.order_id, result.message)


__all__ = ["MoomooBroker"]

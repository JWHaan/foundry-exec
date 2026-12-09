"""An in-memory paper broker: realistic enough to exercise every safety path, offline.

* Marketable limit orders fill at once at the touch; a limit that would not cross is
  left working until ``close_session`` cancels it.
* An optional per-order fee is taken from cash without appearing on the order, like many
  real paper accounts.
* ``refuse`` symbols are rejected before any order exists; ``lose_reply`` symbols (or the next
  ``lose_next_replies`` placements) reach the book but the reply is lost (the engine must not resend them).
* ``set_prices`` moves the market; ``inject_order`` places an order nobody authorised.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from foundry_exec.core.recon import BrokerOrder, BrokerState, OrderState, Position, Side
from foundry_exec.core.gate import PricedOrder, Quote, Status, SubmitResult
from foundry_exec.core.gate import Side as GateSide

from foundry_exec.core.recon import ET


@dataclass
class PaperBroker:
    account_id: str = "paper"
    cash: float = 100_000.0
    prices: dict[str, float] = field(default_factory=dict)
    spread_bps: float = 4.0
    fee_per_order: float = 0.0
    refuse: set[str] = field(default_factory=set)
    lose_reply: set[str] = field(default_factory=set)
    lose_next_replies: int = 0  # lose the reply to the next N placements, any symbol
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    positions: dict[str, float] = field(default_factory=dict)
    orders: list[dict[str, object]] = field(default_factory=list)
    _seq: int = 1000

    # -- market ---------------------------------------------------------------------

    def set_prices(self, prices: Mapping[str, float]) -> None:
        self.prices.update(prices)

    def _touch(self, symbol: str) -> tuple[float, float]:
        mid = self.prices[symbol]
        half = mid * self.spread_bps / 20_000
        return round(mid - half, 2), round(mid + half, 2)

    # -- Broker protocol ------------------------------------------------------------

    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]:
        now = self.clock()
        return {s: Quote(*self._touch(s), now) for s in symbols if s in self.prices}

    def snapshot(self, session: date) -> BrokerState:
        now = self.clock()
        return BrokerState(
            account=self.account_id,
            positions=tuple(
                Position(s, q, self.prices.get(s, 0.0))
                for s, q in sorted(self.positions.items()) if q
            ),
            orders=tuple(
                BrokerOrder(
                    order_id=str(o["id"]), text=str(o["text"]), symbol=str(o["symbol"]),
                    side=Side(str(o["side"])), quantity=float(o["qty"]),  # type: ignore[arg-type]
                    filled_quantity=float(o["filled"]),  # type: ignore[arg-type]
                    avg_fill_price=o["avg"],  # type: ignore[arg-type]
                    state=OrderState(str(o["state"])),
                )
                for o in self.orders if o["session"] == session
            ),
            cash=round(self.cash, 6),
            observed_at=now,
        )  # fmt: skip

    def place(self, order: PricedOrder) -> SubmitResult:
        intent = order.intent
        if intent.symbol in self.refuse:
            return SubmitResult(Status.REJECTED_BY_BROKER, None, "refused by broker")
        if intent.symbol not in self.prices:
            return SubmitResult(Status.REJECTED_BY_BROKER, None, "unknown symbol")
        self._seq += 1
        row: dict[str, object] = {
            "id": str(self._seq), "text": intent.intent_id, "symbol": intent.symbol,
            "side": intent.side.value, "qty": intent.quantity, "filled": 0.0, "avg": None,
            "state": OrderState.WORKING.value,
            "session": self.clock().astimezone(ET).date(), "limit": float(order.limit_price),
        }  # fmt: skip
        self.orders.append(row)
        self._try_fill(row)
        if intent.symbol in self.lose_reply or self.lose_next_replies > 0:
            self.lose_next_replies = max(0, self.lose_next_replies - 1)
            raise TimeoutError("reply lost after the order reached the broker")
        return SubmitResult(Status.SUBMITTED, str(row["id"]), "accepted")

    # -- simulation -----------------------------------------------------------------

    def _try_fill(self, row: dict[str, object]) -> None:
        bid, ask = self._touch(str(row["symbol"]))
        buy = row["side"] == GateSide.BUY.value
        limit = float(row["limit"])  # type: ignore[arg-type]
        if (buy and limit < ask) or (not buy and limit > bid):
            return
        price = ask if buy else bid
        qty = float(row["qty"])  # type: ignore[arg-type]
        sign = 1 if buy else -1
        symbol = str(row["symbol"])
        self.positions[symbol] = self.positions.get(symbol, 0.0) + sign * qty
        self.cash -= sign * qty * price + self.fee_per_order
        row.update(filled=qty, avg=price, state=OrderState.FILLED.value)

    def close_session(self, session: date) -> None:
        for row in self.orders:
            if row["session"] == session and row["state"] == OrderState.WORKING.value:
                row["state"] = OrderState.CANCELLED.value

    def inject_order(self, symbol: str, qty: int) -> None:
        self._seq += 1
        self.orders.append({
            "id": str(self._seq), "text": "", "symbol": symbol, "side": "BUY", "qty": qty,
            "filled": 0.0, "avg": None, "state": OrderState.WORKING.value,
            "session": self.clock().astimezone(ET).date(), "limit": 0.0,
        })  # fmt: skip


__all__ = ["PaperBroker"]

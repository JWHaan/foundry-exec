"""An in-memory, deterministic broker with fault injection. No network, no keys.

Behaves like a paper account closely enough to exercise every safety path:

* Marketable limit orders fill at once at the touch; a limit that does not cross stays
  working until ``close_session`` expires it (or ``hold`` keeps a symbol from filling).
* Cash is economic cash; positions are signed; every order keeps its client tag.

Faults (all off by default, all deterministic):

``lose_reply_on(intent_id=..., nth=..., raise_timeout=...)``
    The order IS created (and may fill) but ``place`` answers UNCERTAIN, or raises
    ``TimeoutError``. The engine must record UNCERTAIN and never resend.
``refuse(symbol=..., intent_id=...)``
    ``place`` answers REJECTED_BY_BROKER and no order exists.
``rogue_order(symbol, qty, side, client_tag="")``
    An order nobody claimed appears at the broker (another app, a person, a bug).
``fee_per_order``
    Cash is debited on each fill without the fee appearing on the order.
``financing_rate`` with ``advance_day(days)``
    Overnight financing on short notional, ``rate / 365`` per calendar day, charged
    straight to cash.
``stale_quotes(symbol, age)``
    Quotes for ``symbol`` carry a timestamp ``age`` in the past.
``unknown_status(intent_id or symbol, raw)``
    The order reports a raw status string this broker's status map does not know.
``fail_reads(n)``
    The next ``n`` snapshot/quote reads raise ``BrokerError``.

Test controls for resting orders: ``fill(order_id, qty=None)`` fills a resting order
(partly or fully) at its limit, and ``reject(order_id)`` marks an unfilled order
rejected. ``export_state()`` and ``restore_state(data)`` save and load the account
(cash, positions, orders) as JSON-safe data, so a simulated account can outlive a
process; the command line uses them.
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from foundry_exec.core.broker import BrokerError
from foundry_exec.core.calendar import ET
from foundry_exec.core.status import classify_status, is_open
from foundry_exec.core.types import (
    CENT,
    ZERO,
    BrokerOrder,
    BrokerSnapshot,
    Clock,
    OrderState,
    Position,
    PricedOrder,
    Quote,
    Side,
    SubmitResult,
    SubmitStatus,
    require_aware,
    system_clock,
    to_decimal,
)

#: The simulator's own raw statuses and what they mean.
SIM_STATUS_MAP: Mapping[str, OrderState] = {
    "new": OrderState.WORKING,
    "partially_filled": OrderState.PARTIAL,
    "filled": OrderState.FILLED,
    "canceled": OrderState.CANCELLED,
    "expired": OrderState.CANCELLED,
    "rejected": OrderState.REJECTED,
}


class ManualClock:
    """A clock you move by hand. ``clock()`` returns the current time."""

    def __init__(self, start: datetime) -> None:
        self.now = require_aware(start, "start")

    def __call__(self) -> datetime:
        return self.now

    def set(self, when: datetime) -> None:
        self.now = require_aware(when, "when")

    def advance(self, delta: timedelta) -> None:
        self.now = self.now + delta


@dataclass
class _Order:
    order_id: str
    client_tag: str
    symbol: str
    side: Side
    qty: Decimal
    limit: Decimal | None
    session: date
    filled: Decimal = ZERO
    avg: Decimal | None = None
    raw_status: str = "new"


@dataclass(frozen=True)
class _LoseReply:
    intent_id: str | None
    nth: int | None
    raise_timeout: bool


class SimulatedBroker:
    """See the module docstring. ``account_id`` defaults to ``"sim-paper"``."""

    def __init__(
        self,
        *,
        account_id: str = "sim-paper",
        cash: object = Decimal("100000"),
        prices: Mapping[str, object] | None = None,
        clock: Clock | None = None,
        seed: int = 0,
        spread_bps: object = Decimal("4"),
        fee_per_order: object = ZERO,
        financing_rate: object = ZERO,
    ) -> None:
        self.account_id = account_id
        self.cash = to_decimal(cash, "cash")
        self.clock: Clock = clock or system_clock
        self.spread_bps = to_decimal(spread_bps, "spread_bps")
        self.fee_per_order = to_decimal(fee_per_order, "fee_per_order")
        self.financing_rate = to_decimal(financing_rate, "financing_rate")
        self.rng = random.Random(seed)
        self.prices: dict[str, Decimal] = {}
        self.positions: dict[str, Decimal] = {}
        self.orders: list[_Order] = []
        self.place_calls: list[str] = []  # intent ids, in call order
        self.cancel_calls: list[str] = []
        self.financing_charged = ZERO
        self.fees_charged = ZERO
        self._seq = 1000
        self._lose: list[_LoseReply] = []
        self._refuse_symbols: set[str] = set()
        self._refuse_intents: set[str] = set()
        self._held: set[str] = set()
        self._stale: dict[str, timedelta] = {}
        self._unknown: dict[str, str] = {}
        self._fail_reads = 0
        if prices:
            self.set_prices(prices)

    # -- market controls --------------------------------------------------------------

    def set_prices(self, prices: Mapping[str, object]) -> None:
        """Set mid prices. Marketable working orders do not fill retroactively."""

        for symbol, price in prices.items():
            value = to_decimal(price, f"price of {symbol}")
            if value <= 0:
                raise ValueError(f"price of {symbol} must be positive")
            self.prices[symbol] = value

    def drift_prices(self, volatility: float = 0.01) -> dict[str, Decimal]:
        """Move every price by a seeded Gaussian step. Deterministic for a seed."""

        for symbol in sorted(self.prices):
            step = Decimal(str(round(self.rng.gauss(0.0, volatility), 6)))
            moved = (self.prices[symbol] * (1 + step)).quantize(CENT, ROUND_HALF_EVEN)
            self.prices[symbol] = max(moved, CENT)
        return dict(self.prices)

    def _touch(self, symbol: str) -> tuple[Decimal, Decimal]:
        mid = self.prices[symbol]
        half = mid * self.spread_bps / Decimal(20_000)
        return (mid - half).quantize(CENT, ROUND_HALF_EVEN), (mid + half).quantize(
            CENT, ROUND_HALF_EVEN
        )

    # -- fault controls --------------------------------------------------------------

    def lose_reply_on(
        self, *, intent_id: str | None = None, nth: int | None = None, raise_timeout: bool = False
    ) -> None:
        """Lose the reply to the placement of ``intent_id``, or to the ``nth`` place()
        call from now (1 = the next one). The order is still created."""

        if (intent_id is None) == (nth is None):
            raise ValueError("give exactly one of intent_id or nth")
        target = None if nth is None else len(self.place_calls) + nth
        self._lose.append(_LoseReply(intent_id, target, raise_timeout))

    def refuse(self, *, symbol: str | None = None, intent_id: str | None = None) -> None:
        """Refuse placements for ``symbol`` or ``intent_id``: no order is created."""

        if symbol is not None:
            self._refuse_symbols.add(symbol)
        if intent_id is not None:
            self._refuse_intents.add(intent_id)

    def hold(self, symbol: str) -> None:
        """Orders for ``symbol`` rest without filling until cancelled or expired."""

        self._held.add(symbol)

    def release(self, symbol: str) -> None:
        self._held.discard(symbol)

    def stale_quotes(self, symbol: str, age: timedelta) -> None:
        """Quotes for ``symbol`` are reported ``age`` old."""

        self._stale[symbol] = age

    def fresh_quotes(self, symbol: str) -> None:
        self._stale.pop(symbol, None)

    def unknown_status(self, key: str, raw: str = "mystery_status") -> None:
        """Report raw status ``raw`` for orders whose intent id or symbol is ``key``."""

        self._unknown[key] = raw

    def fail_reads(self, count: int = 1) -> None:
        self._fail_reads = count

    def rogue_order(
        self, symbol: str, qty: object, side: Side = Side.BUY, client_tag: str = ""
    ) -> str:
        """An order nobody claimed appears, resting (unfilled). Returns its order id."""

        order = self._new_order(client_tag, symbol, Side(side), to_decimal(qty, "qty"), None)
        return order.order_id

    def _find(self, order_id: str) -> _Order:
        for order in self.orders:
            if order.order_id == order_id:
                return order
        raise KeyError(f"no simulated order {order_id!r}")

    def fill(self, order_id: str, qty: object | None = None) -> None:
        """Fill a resting order up to ``qty`` shares in total (default: all of it).

        The fill is at the order's limit (at the mid for an order without one) and
        moves positions and cash at once. ``fee_per_order`` is charged with the
        order's first fill, as for automatic fills.
        """

        order = self._find(order_id)
        if order.raw_status not in ("new", "partially_filled"):
            raise ValueError(f"order {order_id} is {order.raw_status}, not open")
        target = order.qty if qty is None else to_decimal(qty, "qty")
        if not order.filled < target <= order.qty:
            raise ValueError(f"fill to {target} must exceed {order.filled}, at most {order.qty}")
        price = order.limit if order.limit is not None else self.prices[order.symbol]
        self._book_fill(order, target - order.filled, price)

    def reject(self, order_id: str) -> None:
        """Mark an open, unfilled order rejected, as a broker might after accepting it."""

        order = self._find(order_id)
        if order.raw_status != "new" or order.filled != 0:
            raise ValueError(f"only an open, unfilled order can be rejected ({order_id})")
        order.raw_status = "rejected"

    # -- persistence -----------------------------------------------------------------

    def export_state(self) -> dict[str, Any]:
        """The account as JSON-safe data: cash, positions, orders and call history.

        Prices, spread, fees, financing rate and faults are configuration, not state,
        and are not included.
        """

        def text(value: Decimal | None) -> str | None:
            return None if value is None else str(value)

        return {
            "version": 1,
            "account_id": self.account_id,
            "cash": str(self.cash),
            "positions": {s: str(q) for s, q in sorted(self.positions.items())},
            "fees_charged": str(self.fees_charged),
            "financing_charged": str(self.financing_charged),
            "place_calls": list(self.place_calls),
            "cancel_calls": list(self.cancel_calls),
            "seq": self._seq,
            "orders": [
                {
                    "order_id": o.order_id,
                    "client_tag": o.client_tag,
                    "symbol": o.symbol,
                    "side": o.side.value,
                    "qty": str(o.qty),
                    "limit": text(o.limit),
                    "session": o.session.isoformat(),
                    "filled": str(o.filled),
                    "avg": text(o.avg),
                    "raw_status": o.raw_status,
                }
                for o in self.orders
            ],
        }

    def restore_state(self, data: Mapping[str, Any]) -> None:
        """Load what ``export_state`` wrote. The account id must match this broker's."""

        if data.get("account_id") != self.account_id:
            raise ValueError(
                f"saved state is for account {data.get('account_id')!r}, "
                f"this broker is {self.account_id!r}"
            )

        def number(value: object) -> Decimal | None:
            return None if value is None else to_decimal(value, "saved value")

        orders = [
            _Order(
                order_id=str(o["order_id"]),
                client_tag=str(o["client_tag"]),
                symbol=str(o["symbol"]),
                side=Side(o["side"]),
                qty=to_decimal(o["qty"], "qty"),
                limit=number(o["limit"]),
                session=date.fromisoformat(str(o["session"])),
                filled=to_decimal(o["filled"], "filled"),
                avg=number(o["avg"]),
                raw_status=str(o["raw_status"]),
            )
            for o in data["orders"]
        ]
        self.cash = to_decimal(data["cash"], "cash")
        self.positions = {
            str(s): to_decimal(q, f"position {s}") for s, q in data["positions"].items()
        }
        self.fees_charged = to_decimal(data["fees_charged"], "fees_charged")
        self.financing_charged = to_decimal(data["financing_charged"], "financing_charged")
        self.place_calls = [str(i) for i in data["place_calls"]]
        self.cancel_calls = [str(i) for i in data["cancel_calls"]]
        self.orders = orders
        self._seq = int(data["seq"])

    # -- day controls ----------------------------------------------------------------

    def _session(self) -> date:
        return require_aware(self.clock(), "clock()").astimezone(ET).date()

    def close_session(self, session: date | None = None) -> int:
        """Expire every order of ``session`` (default today) that is still working."""

        day = session or self._session()
        expired = 0
        for order in self.orders:
            if order.session == day and order.raw_status in ("new", "partially_filled"):
                order.raw_status = "expired"
                expired += 1
        return expired

    def short_notional(self) -> Decimal:
        return sum(
            (abs(q) * self.prices.get(s, ZERO) for s, q in self.positions.items() if q < 0), ZERO
        )

    def advance_day(self, days: int = 1) -> Decimal:
        """Charge overnight financing for ``days`` calendar days on short notional.
        Returns the charge. Move the clock yourself."""

        if days < 0:
            raise ValueError("days must be non-negative")
        charge = (self.short_notional() * self.financing_rate * days / Decimal(365)).quantize(
            CENT, ROUND_HALF_EVEN
        )
        self.cash -= charge
        self.financing_charged += charge
        return charge

    # -- Broker protocol --------------------------------------------------------------

    def _read(self) -> None:
        if self._fail_reads > 0:
            self._fail_reads -= 1
            raise BrokerError("simulated read failure")

    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]:
        self._read()
        now = self.clock()
        out: dict[str, Quote] = {}
        for symbol in sorted(set(symbols)):
            if symbol not in self.prices:
                continue
            bid, ask = self._touch(symbol)
            out[symbol] = Quote(symbol, bid, ask, now - self._stale.get(symbol, timedelta(0)))
        return out

    def _raw_status(self, order: _Order) -> str:
        for key in (order.client_tag, order.symbol):
            if key and key in self._unknown:
                return self._unknown[key]
        return order.raw_status

    def snapshot(self, session: date) -> BrokerSnapshot:
        """``session``'s orders, plus orders created before it that are still open."""

        self._read()
        orders = []
        for o in self.orders:
            if o.session > session:
                continue
            raw = self._raw_status(o)
            state = classify_status(raw, o.qty, o.filled, SIM_STATUS_MAP)
            if o.session < session and not is_open(state):
                continue
            orders.append(
                BrokerOrder(
                    order_id=o.order_id,
                    client_tag=o.client_tag,
                    symbol=o.symbol,
                    side=o.side,
                    qty=o.qty,
                    filled_qty=o.filled,
                    avg_fill_price=o.avg,
                    raw_status=raw,
                    state=state,
                )
            )
        return BrokerSnapshot(
            account_id=self.account_id,
            session=session,
            observed_at=self.clock(),
            cash=self.cash,
            positions=tuple(
                Position(s, q, self.prices.get(s, ZERO))
                for s, q in sorted(self.positions.items())
                if q != 0
            ),
            orders=tuple(orders),
        )

    def _new_order(
        self, tag: str, symbol: str, side: Side, qty: Decimal, limit: Decimal | None
    ) -> _Order:
        self._seq += 1
        order = _Order(f"sim-{self._seq}", tag, symbol, side, qty, limit, self._session())
        self.orders.append(order)
        return order

    def place(self, order: PricedOrder) -> SubmitResult:
        self.place_calls.append(order.intent_id)
        call_number = len(self.place_calls)
        intent = order.intent
        if intent.symbol in self._refuse_symbols or intent.intent_id in self._refuse_intents:
            return SubmitResult(SubmitStatus.REJECTED_BY_BROKER, None, "refused by broker")
        if intent.symbol not in self.prices:
            return SubmitResult(SubmitStatus.REJECTED_BY_BROKER, None, "unknown symbol")
        if intent.quantity <= 0 or order.limit_price <= 0:
            return SubmitResult(SubmitStatus.REJECTED_BY_BROKER, None, "invalid order")
        created = self._new_order(
            intent.intent_id,
            intent.symbol,
            intent.side,
            Decimal(intent.quantity),
            order.limit_price,
        )
        self._try_fill(created)
        for fault in self._lose:
            if fault.intent_id == intent.intent_id or fault.nth == call_number:
                if fault.raise_timeout:
                    raise TimeoutError("reply lost after the order reached the broker")
                return SubmitResult(SubmitStatus.UNCERTAIN, None, "reply lost")
        return SubmitResult(SubmitStatus.SUBMITTED, created.order_id, "accepted")

    def cancel(self, order_id: str) -> SubmitResult:
        self.cancel_calls.append(order_id)
        for order in self.orders:
            if order.order_id == order_id:
                if order.raw_status not in ("new", "partially_filled"):
                    return SubmitResult(
                        SubmitStatus.REJECTED_BY_BROKER, order_id, f"order is {order.raw_status}"
                    )
                order.raw_status = "canceled"
                return SubmitResult(SubmitStatus.SUBMITTED, order_id, "canceled")
        return SubmitResult(SubmitStatus.REJECTED_BY_BROKER, None, "no such order")

    # -- simulation ------------------------------------------------------------------

    def _try_fill(self, order: _Order) -> None:
        if order.symbol in self._held or order.limit is None:
            return
        bid, ask = self._touch(order.symbol)
        buy = order.side is Side.BUY
        if (buy and order.limit < ask) or (not buy and order.limit > bid):
            return
        self._book_fill(order, order.qty - order.filled, ask if buy else bid)

    def _book_fill(self, order: _Order, qty: Decimal, price: Decimal) -> None:
        """Fill ``qty`` more shares of ``order`` at ``price``; move positions and cash."""

        sign = order.side.sign
        fee = self.fee_per_order if order.filled == 0 else ZERO
        self.positions[order.symbol] = self.positions.get(order.symbol, ZERO) + sign * qty
        self.cash -= sign * qty * price + fee
        self.fees_charged += fee
        total = order.filled + qty
        if order.filled == 0 or order.avg is None:
            order.avg = price
        else:
            order.avg = (order.filled * order.avg + qty * price) / total
        order.filled = total
        order.raw_status = "filled" if total == order.qty else "partially_filled"

    # -- inspection ------------------------------------------------------------------

    def sends_per_intent(self) -> dict[str, int]:
        """How many orders exist per client tag (for "at most once" checks)."""

        counts: dict[str, int] = {}
        for order in self.orders:
            if order.client_tag:
                counts[order.client_tag] = counts.get(order.client_tag, 0) + 1
        return counts


__all__ = ["SIM_STATUS_MAP", "ManualClock", "SimulatedBroker"]

"""The broker contract: the only things the engine needs from a broker.

Rules every implementation must follow, because the safety guarantees depend on them
(``foundry_exec.testing.broker_conformance`` checks them):

1. ``snapshot(session)`` is ONE consistent read: economic cash, every position (signed,
   negative is short), every order created for ``session`` (including filled, cancelled
   and rejected ones), and every order created before ``session`` that is still open,
   whatever day it was created. Each order carries the client tag it was placed with.
   Orders created after ``session`` are left out. Without the still-open orders, an
   order nobody claimed that rests from an earlier day (a GTC order entered by hand the
   evening before) would never be seen, and could never halt the engine.
2. ``quotes(symbols)`` returns timestamped bid/ask. Omit a symbol rather than guess;
   ``Quote.at`` is the broker's observation time, so the gate can withhold stale prices.
3. ``place(order)`` sends the order **at most once** and never retries. It tags the
   order with ``order.intent_id`` (client order id, or order text). It returns
   ``REJECTED_BY_BROKER`` only when the broker definitively refused and no order exists;
   anything unclear (timeout, 5xx, unexpected reply) is ``UNCERTAIN``. It may raise; the
   engine records an exception as ``UNCERTAIN`` and never resends.
4. ``cancel(order_id)`` asks the broker to cancel one order, once. The engine only calls
   it for orders whose client tag is a claim it wrote.
5. Failed reads raise ``BrokerError``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from typing import Protocol, runtime_checkable

from foundry_exec.core.types import BrokerSnapshot, PricedOrder, Quote, SubmitResult


class BrokerError(Exception):
    """A broker read failed. Reads may be retried; the engine treats it as no-trade."""


@runtime_checkable
class Broker(Protocol):
    #: Stable account identifier. Engine state is bound to exactly one account.
    account_id: str

    def snapshot(self, session: date) -> BrokerSnapshot:
        """Cash, positions, ``session``'s orders and every still-open order created
        before it, observed together, now."""
        ...

    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]:
        """Latest timestamped bid/ask per symbol. Omit any symbol you cannot quote."""
        ...

    def place(self, order: PricedOrder) -> SubmitResult:
        """Send one day limit order tagged with ``order.intent_id``. Never retry."""
        ...

    def cancel(self, order_id: str) -> SubmitResult:
        """Request cancellation of one order. Never retry."""
        ...


__all__ = ["Broker", "BrokerError"]

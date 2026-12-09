"""The broker interface: the only thing the engine needs from your broker.

Implement these four methods and the engine can trade through it. Three
implementations ship with the package:

* ``foundry_exec.brokers.paper.PaperBroker``: in-memory simulator, no network.
* ``foundry_exec.brokers.alpaca.AlpacaPaperBroker``: Alpaca paper trading (REST).
* ``foundry_exec.brokers.moomoo.MoomooBroker``: Moomoo paper trading over MCP.

Rules every implementation must follow, because the safety guarantees depend on them:

1. ``place`` sends the order exactly once and never retries. It tags the order with
   ``order.intent.intent_id`` (as the client order id, or order text) so reconciliation
   can match the broker's order back to the claim written before it was sent.
2. ``place`` returns ``REJECTED_BY_BROKER`` only when the broker definitively refused
   and no order exists. Anything unclear (timeout, 5xx, unexpected reply) is
   ``UNCERTAIN``: the engine never resends it, reconciliation decides what happened.
3. ``snapshot`` reports economic cash, every position (signed: negative is short) and
   every order placed for ``session``, including filled, cancelled and rejected ones.
4. ``quotes`` returns timestamped bid/ask; the gate withholds stale or crossed quotes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from typing import Protocol, runtime_checkable

from foundry_exec.core.recon import BrokerState
from foundry_exec.core.gate import PricedOrder, Quote, SubmitResult


class BrokerError(Exception):
    """A broker read failed. Reads may be retried; the engine treats this as no-trade."""


@runtime_checkable
class Broker(Protocol):
    #: A stable identifier for the account. The engine refuses a state folder that was
    #: initialised against a different account.
    account_id: str

    def snapshot(self, session: date) -> BrokerState:
        """Positions, cash and this session's orders, observed now."""
        ...

    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]:
        """Latest bid/ask per symbol. Omit a symbol rather than guess its quote."""
        ...

    def place(self, order: PricedOrder) -> SubmitResult:
        """Send one marketable limit, day order, tagged with its intent id. Never retry."""
        ...


__all__ = ["Broker", "BrokerError"]

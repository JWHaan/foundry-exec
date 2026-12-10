"""Classify a broker's order status without guessing (decision 2026-11-21).

On 2026-11-20 an order status code nobody had verified raised inside the order-history
read and crashed the post-trade step. The rule since then:

* A status the adapter knows maps directly to an ``OrderState``.
* An unknown status is classified **only** from the fill quantities:
  ``filled == qty`` is FILLED, ``0 < filled < qty`` is PARTIAL, and nothing filled is
  ``UNKNOWN_UNFILLED``. That last state counts as still open: it blocks new orders for
  the session and is never assumed cancelled or rejected.
* Classification never raises, whatever the broker sends.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal

from foundry_exec.core.types import OPEN_STATES, ZERO, OrderState, to_decimal


def normalise_status(raw_status: object) -> str:
    """The lookup key for a raw status: ``str(raw).strip().lower()``."""

    try:
        return str(raw_status).strip().lower()
    except Exception:  # a hostile __str__ must not crash a read
        return ""


def classify_from_fills(qty: object, filled_qty: object) -> OrderState:
    """FILLED / PARTIAL / UNKNOWN_UNFILLED from quantities alone. Never raises."""

    try:
        total: Decimal = to_decimal(qty, "qty")
        filled: Decimal = to_decimal(filled_qty, "filled_qty")
    except ValueError:
        return OrderState.UNKNOWN_UNFILLED
    if filled <= ZERO or total <= ZERO:
        return OrderState.UNKNOWN_UNFILLED
    if filled >= total:
        return OrderState.FILLED
    return OrderState.PARTIAL


def classify_status(
    raw_status: object,
    qty: object,
    filled_qty: object,
    known_map: Mapping[str, OrderState],
) -> OrderState:
    """Map ``raw_status`` through ``known_map`` (keys normalised, see
    ``normalise_status``); classify anything else from fills.

    A known FILLED status whose fills disagree (``filled != qty``) is not trusted either:
    it is classified from the fills, which is never less cautious.
    """

    key = normalise_status(raw_status)
    known = {normalise_status(k): v for k, v in known_map.items()}
    state = known.get(key)
    if state is None:
        return classify_from_fills(qty, filled_qty)
    if state is OrderState.FILLED and classify_from_fills(qty, filled_qty) is not state:
        return classify_from_fills(qty, filled_qty)
    return OrderState(state)


def is_open(state: OrderState) -> bool:
    """True when an order in ``state`` may still trade (blocks new orders)."""

    return state in OPEN_STATES


__all__ = ["classify_from_fills", "classify_status", "is_open", "normalise_status"]

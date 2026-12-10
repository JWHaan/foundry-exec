from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from foundry_exec.core.status import classify_from_fills, classify_status, is_open
from foundry_exec.core.types import (
    BrokerOrder,
    BrokerSnapshot,
    Intent,
    OrderState,
    Position,
    PricedOrder,
    Quote,
    Side,
    SubmitResult,
    SubmitStatus,
    to_decimal,
)

NOW = datetime(2026, 12, 7, 15, tzinfo=UTC)
KNOWN = {"new": OrderState.WORKING, "filled": OrderState.FILLED, "canceled": OrderState.CANCELLED}


def test_to_decimal_is_exact_and_refuses_junk() -> None:
    assert to_decimal(0.1) == Decimal("0.1")
    assert to_decimal("50.08") == Decimal("50.08")
    assert to_decimal(-0.0) == 0
    for bad in (True, None, "abc", float("nan"), float("inf"), [1]):
        with pytest.raises(ValueError):
            to_decimal(bad)


def test_quote_requires_aware_time_and_converts_money() -> None:
    quote = Quote("AAA", 49.98, "50.02", NOW)
    assert quote.bid == Decimal("49.98") and quote.mid == Decimal("50.00") and quote.usable
    assert not Quote("AAA", 50.1, 50.0, NOW).usable  # crossed
    with pytest.raises(ValueError):
        Quote("AAA", 1, 2, datetime(2026, 12, 7, 15))  # naive


def test_priced_order_exposes_its_intent_tag() -> None:
    intent = Intent("intent_x", date(2026, 12, 7), "AAA", Side.BUY, 10, Decimal(50))
    order = PricedOrder(intent, "50.1")
    assert order.intent_id == "intent_x" and order.limit_text == "50.10"
    assert intent.notional == Decimal(500)
    with pytest.raises(ValueError):
        Intent("i", date(2026, 12, 7), "AAA", Side.BUY, 10.0, Decimal(1))  # type: ignore[arg-type]


def test_submit_result_cannot_be_claimed() -> None:
    with pytest.raises(ValueError):
        SubmitResult(SubmitStatus.CLAIMED)


def test_snapshot_helpers() -> None:
    snap = BrokerSnapshot(
        "acc", date(2026, 12, 7), NOW, "100", (Position("AAA", 5), Position("BBB", 0))
    )
    assert snap.cash == Decimal(100) and snap.position("AAA") == 5
    assert snap.held_symbols() == frozenset({"AAA"})


@pytest.mark.parametrize(
    ("raw", "qty", "filled", "state"),
    [
        ("new", 10, 0, OrderState.WORKING),
        ("FILLED ", 10, 10, OrderState.FILLED),
        ("canceled", 10, 3, OrderState.CANCELLED),
        ("weird_code_77", 10, 10, OrderState.FILLED),
        ("weird_code_77", 10, 4, OrderState.PARTIAL),
        ("weird_code_77", 10, 0, OrderState.UNKNOWN_UNFILLED),
        (12, "10", "0", OrderState.UNKNOWN_UNFILLED),
        ("filled", 10, 4, OrderState.PARTIAL),  # a "filled" that is not: trust the fills
        ("weird", "junk", None, OrderState.UNKNOWN_UNFILLED),  # never raises
    ],
)
def test_classify_status(raw: object, qty: object, filled: object, state: OrderState) -> None:
    assert classify_status(raw, qty, filled, KNOWN) is state


def test_classify_never_raises_on_hostile_status() -> None:
    class Hostile:
        def __str__(self) -> str:
            raise RuntimeError("boom")

    assert classify_status(Hostile(), 1, 0, KNOWN) is OrderState.UNKNOWN_UNFILLED
    assert classify_from_fills(0, 0) is OrderState.UNKNOWN_UNFILLED


def test_unknown_unfilled_counts_as_open() -> None:
    assert is_open(OrderState.UNKNOWN_UNFILLED) and is_open(OrderState.PARTIAL)
    assert not is_open(OrderState.CANCELLED) and not is_open(OrderState.FILLED)


def test_broker_order_normalises_fields() -> None:
    order = BrokerOrder("1", None, "AAA", "BUY", "2", 0, None, "new", "working")  # type: ignore[arg-type]
    assert order.client_tag == "" and order.side is Side.BUY and order.qty == 2
    assert order.state is OrderState.WORKING

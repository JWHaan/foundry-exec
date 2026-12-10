"""AlpacaPaperBroker against a fake server speaking Alpaca's documented v2 JSON shapes."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from foundry_exec import Engine, open_state_folder
from foundry_exec.adapters.alpaca import (
    DATA_HOST,
    STATUS_MAP,
    TRADING_HOST,
    AlpacaPaperBroker,
)
from foundry_exec.core.broker import Broker, BrokerError
from foundry_exec.core.calendar import ET
from foundry_exec.core.types import Intent, OrderState, PricedOrder, Side
from foundry_exec.core.types import SubmitStatus as Status
from tests.fakes.fake_alpaca import FakeAlpaca

DAY = date(2026, 12, 7)


class Clock:
    def __init__(self) -> None:
        self.now = datetime.combine(DAY, time(10, 0), ET)

    def __call__(self) -> datetime:
        return self.now


def broker(clock=None) -> tuple[AlpacaPaperBroker, FakeAlpaca]:  # type: ignore[no-untyped-def]
    clock = clock or Clock()
    server = FakeAlpaca(clock)
    return AlpacaPaperBroker("key", "secret", transport=server, clock=clock), server


def order(symbol: str = "AAA", qty: int = 10) -> PricedOrder:
    return PricedOrder(Intent("intent_abc", DAY, symbol, Side.BUY, qty, Decimal("50")), "50.07")


def test_is_a_broker_and_reads_account() -> None:
    b, _ = broker()
    assert isinstance(b, Broker) and b.account_id == "PA123"


def test_only_paper_and_data_hosts_are_ever_called() -> None:
    b, server = broker()
    b.snapshot(DAY), b.quotes(["AAA"]), b.place(order())
    assert all(u.startswith((TRADING_HOST, DATA_HOST)) for _, u in server.requests)
    assert "paper-api" in TRADING_HOST


def test_place_sends_a_day_limit_tagged_with_the_intent_id() -> None:
    b, server = broker()
    result = b.place(order())
    assert result.status is Status.SUBMITTED and result.broker_order_id == "ord-1"
    assert server.orders[0]["client_order_id"] == "intent_abc"


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ((422, {"message": "insufficient qty"}), Status.REJECTED_BY_BROKER),
        ((403, {"message": "forbidden"}), Status.REJECTED_BY_BROKER),
        # The tag is already in use: an order with it may exist, so this is no refusal.
        ((422, {"message": "client_order_id must be unique"}), Status.UNCERTAIN),
        ((500, None), Status.UNCERTAIN),
        ((200, {"unexpected": True}), Status.UNCERTAIN),
        ((200, {"id": "x", "client_order_id": "someone-else"}), Status.UNCERTAIN),
        (TimeoutError("read timed out"), Status.UNCERTAIN),
    ],
)
def test_placement_outcomes_never_guess(reply: Any, expected: Status) -> None:
    b, server = broker()
    server.next_post = reply
    assert b.place(order()).status is expected


def test_snapshot_parses_positions_orders_cash() -> None:
    b, _ = broker()
    b.place(order("AAA", 10))
    snap = b.snapshot(DAY)
    assert [(p.symbol, p.quantity) for p in snap.positions] == [("AAA", 10)]
    (o,) = snap.orders
    assert (o.client_tag, o.state, o.filled_qty) == ("intent_abc", OrderState.FILLED, 10)
    assert snap.cash == Decimal("100000") - 10 * Decimal("50.02")


def test_calculated_status_is_classified_from_the_fills() -> None:
    """Alpaca's "calculated" means done for the day, settlement pending: a fully filled
    order is FILLED, not WORKING (which would suspend after the close)."""

    assert "calculated" not in STATUS_MAP
    b, server = broker()
    filled = b.place(order("AAA", 10))
    resting = b.place(PricedOrder(Intent("intent_r", DAY, "BBB", Side.BUY, 4, 120), "100.00"))
    for placed in (filled, resting):
        server.set_status(str(placed.broker_order_id), "calculated")
    states = {o.symbol: o.state for o in b.snapshot(DAY).orders}
    assert states == {"AAA": OrderState.FILLED, "BBB": OrderState.UNKNOWN_UNFILLED}


def test_open_orders_from_earlier_days_are_listed() -> None:
    clock = Clock()
    b, server = broker(clock)
    resting = b.place(PricedOrder(Intent("intent_r", DAY, "BBB", Side.BUY, 4, 120), "100.00"))
    b.place(order("AAA", 10))  # fills at once
    clock.now += timedelta(days=3)
    later = b.snapshot(DAY + timedelta(days=3))
    assert [o.order_id for o in later.orders] == [resting.broker_order_id]
    assert not b.snapshot(DAY - timedelta(days=1)).orders  # nothing created after it
    assert any("status=open" in url for _, url in server.requests)


def test_bad_quotes_are_omitted_not_guessed() -> None:
    b, server = broker()
    server.quotes["BBB"] = ("n/a", 120.0)  # type: ignore[assignment]
    assert set(b.quotes(["AAA", "BBB"])) == {"AAA"}


def test_truncated_order_history_is_refused() -> None:
    b, server = broker()
    server.orders = [{"id": str(i)} for i in range(500)]
    with pytest.raises(BrokerError):
        b.snapshot(DAY)


def test_blocked_account_is_refused() -> None:
    clock = Clock()
    server = FakeAlpaca(clock)
    original = server.__call__

    def blocked(method, url, headers, body):  # type: ignore[no-untyped-def]
        status, data = original(method, url, headers, body)
        if url.endswith("/v2/account"):
            data["trading_blocked"] = True
        return status, data

    with pytest.raises(BrokerError):
        AlpacaPaperBroker("key", "secret", transport=blocked, clock=clock)


def test_engine_runs_end_to_end_on_alpaca_shapes(tmp_path: Path) -> None:
    clock = Clock()
    b, server = broker(clock)

    class TwoNames:
        name = "two"
        universe = ("AAA", "BBB")

        def target_weights(self, ctx):  # type: ignore[no-untyped-def]
            return {"AAA": 0.04, "BBB": 0.04}

    claims, state = open_state_folder(tmp_path / "s", clock=clock)
    engine = Engine(TwoNames(), b, claims, state, clock=clock)
    engine.initialise()
    report = engine.run_session()
    assert report.status == "traded" and report.guard == ["pre-trade clean", "post-trade clean"]
    assert server.positions == {"AAA": 80, "BBB": 33}
    clock.now += timedelta(days=1)
    assert engine.run_session().guard[0] == "pre-trade clean"

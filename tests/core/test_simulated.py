from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from foundry_exec.core.broker import Broker, BrokerError
from foundry_exec.core.gate import intent_id
from foundry_exec.core.simulated import ManualClock, SimulatedBroker
from foundry_exec.core.types import Intent, OrderState, PricedOrder, Side, SubmitStatus
from tests.core.helpers import MON, at


def sim(**kw: object) -> SimulatedBroker:
    return SimulatedBroker(
        account_id="sim",
        prices={"AAA": 50, "BBB": 100},
        clock=ManualClock(at(MON)),
        **kw,  # type: ignore[arg-type]
    )


def order(
    symbol: str = "AAA", qty: int = 10, side: Side = Side.BUY, limit: str = "60"
) -> PricedOrder:
    iid = intent_id(MON, "t", symbol, side, qty)
    return PricedOrder(Intent(iid, MON, symbol, side, qty, Decimal(50)), limit)


def test_is_a_broker_and_fills_marketable_limits() -> None:
    b = sim(fee_per_order="0.99")
    assert isinstance(b, Broker)
    result = b.place(order())
    assert result.status is SubmitStatus.SUBMITTED
    snap = b.snapshot(MON)
    (o,) = snap.orders
    assert (o.client_tag, o.state, o.filled_qty) == (order().intent_id, OrderState.FILLED, 10)
    assert snap.position("AAA") == 10
    assert snap.cash == Decimal(100_000) - 10 * Decimal("50.01") - Decimal("0.99")
    assert b.snapshot(MON + timedelta(days=1)).orders == ()


def test_non_marketable_limit_rests_then_expires() -> None:
    b = sim()
    b.place(order(limit="40"))
    assert b.snapshot(MON).orders[0].state is OrderState.WORKING
    assert b.close_session(MON) == 1
    assert b.snapshot(MON).orders[0].state is OrderState.CANCELLED


@pytest.mark.parametrize("raise_timeout", [False, True])
def test_lost_reply_still_creates_the_order(raise_timeout: bool) -> None:
    b = sim()
    b.lose_reply_on(intent_id=order().intent_id, raise_timeout=raise_timeout)
    if raise_timeout:
        with pytest.raises(TimeoutError):
            b.place(order())
    else:
        assert b.place(order()).status is SubmitStatus.UNCERTAIN
    assert b.snapshot(MON).orders[0].client_tag == order().intent_id


def test_lose_nth_reply() -> None:
    b = sim()
    b.lose_reply_on(nth=2)
    assert b.place(order("AAA")).status is SubmitStatus.SUBMITTED
    assert b.place(order("BBB")).status is SubmitStatus.UNCERTAIN
    with pytest.raises(ValueError):
        b.lose_reply_on()


def test_refusal_creates_no_order() -> None:
    b = sim()
    b.refuse(symbol="AAA")
    b.refuse(intent_id=order("BBB").intent_id)
    assert b.place(order("AAA")).status is SubmitStatus.REJECTED_BY_BROKER
    assert b.place(order("BBB")).status is SubmitStatus.REJECTED_BY_BROKER
    assert b.place(order("ZZZ")).status is SubmitStatus.REJECTED_BY_BROKER
    assert b.snapshot(MON).orders == ()


def test_rogue_order_unknown_status_and_cancel() -> None:
    b = sim()
    rogue = b.rogue_order("BBB", 5)
    b.hold("AAA")
    b.place(order("AAA"))
    b.unknown_status("AAA", "status_code_11")
    orders = {o.symbol: o for o in b.snapshot(MON).orders}
    assert orders["BBB"].client_tag == "" and orders["BBB"].order_id == rogue
    assert orders["AAA"].raw_status == "status_code_11"
    assert orders["AAA"].state is OrderState.UNKNOWN_UNFILLED
    assert b.cancel(orders["AAA"].order_id).status is SubmitStatus.SUBMITTED
    assert b.cancel(orders["AAA"].order_id).status is SubmitStatus.REJECTED_BY_BROKER
    assert b.cancel("nope").status is SubmitStatus.REJECTED_BY_BROKER


def test_financing_on_short_notional() -> None:
    b = sim(financing_rate="0.05")
    b.place(order("BBB", 20, Side.SELL, limit="90"))
    cash = b.cash
    charge = b.advance_day(3)
    assert charge == (20 * Decimal(100) * Decimal("0.05") * 3 / 365).quantize(Decimal("0.01"))
    assert b.cash == cash - charge and b.snapshot(MON).position("BBB") == -20


def test_stale_quotes_and_read_failures() -> None:
    b = sim()
    b.stale_quotes("AAA", timedelta(minutes=10))
    quotes = b.quotes(["AAA", "BBB", "ZZZ"])
    assert set(quotes) == {"AAA", "BBB"}
    assert quotes["AAA"].at == at(MON) - timedelta(minutes=10) and quotes["BBB"].at == at(MON)
    b.fail_reads(1)
    with pytest.raises(BrokerError):
        b.snapshot(MON)
    b.snapshot(MON)


def test_seeded_drift_is_deterministic() -> None:
    assert sim(seed=3).drift_prices() == sim(seed=3).drift_prices()
    assert sim(seed=3).drift_prices() != sim(seed=4).drift_prices()


def test_manual_clock() -> None:
    clock = ManualClock(at(MON))
    clock.advance(timedelta(hours=1))
    assert clock() == at(MON, 11)
    with pytest.raises(ValueError):
        clock.set(at(MON).replace(tzinfo=None))
    assert date(2026, 12, 7) == MON


def test_fill_and_reject_controls_for_resting_orders() -> None:
    b = sim(fee_per_order="1")
    first = b.place(order(qty=10, limit="40")).broker_order_id
    second = b.place(order(symbol="BBB", qty=5, limit="90")).broker_order_id
    assert first is not None and second is not None
    b.fill(first, 4)
    snap = b.snapshot(MON)
    (partial,) = [o for o in snap.orders if o.order_id == first]
    assert (partial.state, partial.filled_qty, partial.avg_fill_price) == (
        OrderState.PARTIAL,
        4,
        Decimal(40),
    )
    assert snap.cash == Decimal(100_000) - 4 * Decimal(40) - 1  # fee with the first fill
    b.fill(first)
    assert b.snapshot(MON).position("AAA") == 10
    assert b.cash == Decimal(100_000) - 10 * Decimal(40) - 1
    with pytest.raises(ValueError):
        b.fill(first)  # already filled
    b.reject(second)
    (rejected,) = [o for o in b.snapshot(MON).orders if o.order_id == second]
    assert rejected.state is OrderState.REJECTED and b.positions.get("BBB") is None
    with pytest.raises(KeyError):
        b.reject("sim-404")


def test_export_and_restore_state_round_trip() -> None:
    b = sim(fee_per_order="0.5")
    b.place(order())
    resting = b.place(order(symbol="BBB", qty=3, limit="90")).broker_order_id
    b.rogue_order("BBB", 2, Side.SELL, client_tag="foreign")
    saved = b.export_state()
    restored = sim(fee_per_order="0.5")
    restored.restore_state(saved)
    assert restored.snapshot(MON) == b.snapshot(MON)
    assert restored.place_calls == b.place_calls and restored.export_state() == saved
    assert restored.rogue_order("AAA", 1) not in {o.order_id for o in b.orders}
    assert resting is not None
    restored.fill(resting)  # restored orders are live orders
    other = SimulatedBroker(account_id="other", prices={"AAA": 50}, clock=b.clock)
    with pytest.raises(ValueError, match="account"):
        other.restore_state(saved)

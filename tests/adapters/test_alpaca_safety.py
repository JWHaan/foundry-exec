"""Alpaca adapter: paper only by construction, cancel, and consistent snapshots."""

from __future__ import annotations

import dataclasses
import inspect
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import pytest

from foundry_exec.adapters import alpaca
from foundry_exec.adapters.alpaca import (
    DATA_HOST,
    TRADING_HOST,
    AlpacaPaperBroker,
    urllib_transport,
)
from foundry_exec.core.broker import BrokerError
from foundry_exec.core.calendar import ET
from foundry_exec.core.simulated import ManualClock
from foundry_exec.core.types import Intent, OrderState, PricedOrder, Side
from foundry_exec.core.types import SubmitStatus as Status
from tests.fakes.fake_alpaca import FakeAlpaca

DAY = date(2026, 12, 7)


def make() -> tuple[AlpacaPaperBroker, FakeAlpaca]:
    clock = ManualClock(datetime.combine(DAY, time(10, 0), ET))
    server = FakeAlpaca(clock)
    return AlpacaPaperBroker("key", "secret", transport=server, clock=clock), server


def resting(iid: str = "intent_rest") -> PricedOrder:
    return PricedOrder(Intent(iid, DAY, "AAA", Side.BUY, 5, Decimal("50")), "40.00")


# -- paper only ---------------------------------------------------------------------


def test_trading_host_is_the_paper_host_and_not_configurable() -> None:
    assert TRADING_HOST == "https://paper-api.alpaca.markets"
    assert DATA_HOST == "https://data.alpaca.markets"
    names = {f.name for f in dataclasses.fields(AlpacaPaperBroker) if f.init}
    assert names == {"key_id", "secret_key", "transport", "feed", "clock"}
    params = set(inspect.signature(AlpacaPaperBroker).parameters)
    assert not params & {"host", "base_url", "url", "trading_host", "endpoint"}
    _, server = make()
    with pytest.raises(TypeError):
        AlpacaPaperBroker("key", "secret", transport=server, base_url="https://api.alpaca.markets")  # type: ignore[call-arg]


def test_live_keys_are_refused_before_any_request() -> None:
    _, server = make()
    server.requests.clear()
    with pytest.raises(BrokerError, match="LIVE"):
        AlpacaPaperBroker("AKLIVEKEY123", "secret", transport=server)
    assert server.requests == []


def test_a_live_base_url_in_the_environment_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APCA_API_KEY_ID", "PKPAPER")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "secret")
    monkeypatch.setenv("APCA_API_BASE_URL", "https://api.alpaca.markets")
    with pytest.raises(BrokerError, match="only trades on"):
        AlpacaPaperBroker.from_env()


def test_no_request_can_leave_the_two_fixed_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    broker, server = make()
    monkeypatch.setattr(alpaca, "TRADING_HOST", "https://api.alpaca.markets")
    server.requests.clear()
    with pytest.raises(BrokerError, match="refusing to contact"):
        broker.snapshot(DAY)
    assert broker.place(resting()).status is Status.UNCERTAIN  # refused locally: no request
    assert server.requests == []


def test_default_transport_refuses_other_hosts_without_connecting() -> None:
    send = urllib_transport()
    with pytest.raises(BrokerError, match="refusing to contact"):
        send("GET", "https://api.alpaca.markets/v2/account", {}, None)


def test_default_transport_never_follows_redirects() -> None:
    handler = alpaca._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://elsewhere") is None


def test_unknown_feed_is_refused() -> None:
    _, server = make()
    with pytest.raises(BrokerError, match="feed"):
        AlpacaPaperBroker("key", "secret", transport=server, feed="iex&x=1")


# -- cancel ---------------------------------------------------------------------------


def test_cancel_sends_one_delete_for_the_order() -> None:
    broker, server = make()
    placed = broker.place(resting())
    assert placed.status is Status.SUBMITTED and placed.broker_order_id
    result = broker.cancel(placed.broker_order_id)
    assert result.status is Status.SUBMITTED
    deletes = [u for m, u in server.requests if m == "DELETE"]
    assert deletes == [f"{TRADING_HOST}/v2/orders/{placed.broker_order_id}"]
    (order,) = broker.snapshot(DAY).orders
    assert order.state is OrderState.CANCELLED


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ((422, {"message": "order is not cancelable"}), Status.REJECTED_BY_BROKER),
        ((404, {"message": "order not found"}), Status.REJECTED_BY_BROKER),
        ((500, None), Status.UNCERTAIN),
        ((200, "<html>"), Status.SUBMITTED),
        (TimeoutError("timed out"), Status.UNCERTAIN),
    ],
)
def test_cancel_outcomes(reply: Any, expected: Status) -> None:
    broker, server = make()

    def answer(method: str, url: str, headers: Any, body: Any) -> tuple[int, Any]:
        if method == "DELETE":
            server.requests.append((method, url))
            if isinstance(reply, Exception):
                raise reply
            return reply  # type: ignore[no-any-return]
        return server(method, url, headers, body)

    broker.transport = answer
    assert broker.cancel("ord-9").status is expected
    assert server.delete_requests() == 1


def test_cancel_with_an_empty_id_sends_nothing() -> None:
    broker, server = make()
    assert broker.cancel(" ").status is Status.REJECTED_BY_BROKER
    assert server.delete_requests() == 0


def test_order_ids_are_url_quoted_in_cancel() -> None:
    broker, server = make()
    broker.cancel("../account")
    assert server.requests[-1] == ("DELETE", f"{TRADING_HOST}/v2/orders/..%2Faccount")


# -- snapshots -----------------------------------------------------------------------


def test_snapshot_rereads_when_a_fill_lands_mid_read() -> None:
    broker, server = make()
    placed = broker.place(resting())
    assert placed.broker_order_id
    original = server.__call__
    landed = []

    def fill_during_account_read(method: str, url: str, headers: Any, body: Any) -> Any:
        if url.endswith("/v2/account") and not landed:
            landed.append(True)
            server.fill(placed.broker_order_id)  # type: ignore[arg-type]
        return original(method, url, headers, body)

    broker.transport = fill_during_account_read
    snap = broker.snapshot(DAY)
    assert snap.position("AAA") == 5 and snap.orders[0].state is OrderState.FILLED
    assert snap.cash == Decimal("100000") - 5 * Decimal("40.00")


def test_snapshot_gives_up_if_orders_never_settle() -> None:
    broker, server = make()
    broker.place(resting())
    original = server.__call__
    tick = [0]

    def always_changing(method: str, url: str, headers: Any, body: Any) -> Any:
        status, data = original(method, url, headers, body)
        if "/v2/orders?" in url:
            tick[0] += 1
            data[0]["status"] = f"status_{tick[0]}"
        return status, data

    broker.transport = always_changing
    with pytest.raises(BrokerError, match="kept changing"):
        broker.snapshot(DAY)


def test_shorts_are_negative_whichever_sign_alpaca_uses() -> None:
    broker, server = make()
    server.positions["AAA"] = Decimal("-10")
    original = server.__call__

    def unsigned(method: str, url: str, headers: Any, body: Any) -> Any:
        status, data = original(method, url, headers, body)
        if url.endswith("/v2/positions"):
            for row in data:
                row["qty"] = row["qty"].lstrip("-")
        return status, data

    assert broker.snapshot(DAY).position("AAA") == -10
    broker.transport = unsigned
    assert broker.snapshot(DAY).position("AAA") == -10


def test_orders_of_any_asset_class_or_tag_are_reported() -> None:
    broker, server = make()
    server.orders.append(
        {
            "id": "crypto-1",
            "client_order_id": "",
            "symbol": "BTC/USD",
            "side": "buy",
            "qty": None,
            "notional": "100",
            "filled_qty": "0",
            "filled_avg_price": None,
            "status": "new",
            "asset_class": "crypto",
        }
    )
    (order,) = broker.snapshot(DAY).orders
    assert order.order_id == "crypto-1" and order.client_tag == ""
    assert order.state is OrderState.WORKING


@pytest.mark.parametrize(
    "row",
    [
        {"id": "x", "symbol": "AAA", "side": "sideways", "qty": "1", "status": "new"},
        {"symbol": "AAA", "side": "buy", "qty": "1", "status": "new"},
        {"id": "x", "symbol": "AAA", "side": "buy", "qty": "lots", "status": "new"},
    ],
)
def test_malformed_order_rows_fail_the_read(row: dict[str, Any]) -> None:
    broker, server = make()
    server.orders.append(row)
    with pytest.raises(BrokerError):
        broker.snapshot(DAY)


def test_garbled_reads_raise_broker_error() -> None:
    broker, _ = make()
    broker.transport = lambda m, u, h, b: (200, "<html>maintenance</html>")
    with pytest.raises(BrokerError):
        broker.snapshot(DAY)
    with pytest.raises(BrokerError):
        broker.quotes(["AAA"])

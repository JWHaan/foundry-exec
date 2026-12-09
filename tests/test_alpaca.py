"""AlpacaPaperBroker against a fake server speaking Alpaca's documented v2 JSON shapes."""

from __future__ import annotations

import json
import urllib.parse
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from foundry_exec import Engine, StateStore
from foundry_exec.broker import Broker, BrokerError
from foundry_exec.brokers.alpaca import DATA_HOST, TRADING_HOST, AlpacaPaperBroker
from foundry_exec.core.gate import Intent, PricedOrder, Side, Status
from foundry_exec.core.recon import ET, OrderState

DAY = date(2026, 12, 7)


class FakeAlpaca:
    """Enough of the paper API to run sessions: fills marketable limits at once."""

    def __init__(self, clock) -> None:  # type: ignore[no-untyped-def]
        self.clock = clock
        self.cash = 100_000.0
        self.positions: dict[str, float] = {}
        self.orders: list[dict[str, Any]] = []
        self.quotes = {"AAA": (49.98, 50.02), "BBB": (119.95, 120.05)}
        self.requests: list[tuple[str, str]] = []
        self.next_post: tuple[int, Any] | Exception | None = None

    def __call__(self, method: str, url: str, headers, body):  # type: ignore[no-untyped-def]
        assert headers["APCA-API-KEY-ID"] == "key" and headers["APCA-API-SECRET-KEY"] == "secret"
        self.requests.append((method, url))
        parsed = urllib.parse.urlparse(url)
        host = f"{parsed.scheme}://{parsed.netloc}"
        query = urllib.parse.parse_qs(parsed.query)
        if host == DATA_HOST and parsed.path == "/v2/stocks/quotes/latest":
            symbols = query["symbols"][0].split(",")
            t = self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z")
            return 200, {"quotes": {s: {"bp": b, "ap": a, "bs": 1, "as": 1, "t": t}
                                    for s, (b, a) in self.quotes.items() if s in symbols}}  # fmt: skip
        assert host == TRADING_HOST, f"unexpected host {host}"
        if parsed.path == "/v2/account":
            return 200, {"id": "uuid-1", "account_number": "PA123", "status": "ACTIVE",
                         "cash": f"{self.cash:.2f}", "trading_blocked": False,
                         "account_blocked": False}  # fmt: skip
        if parsed.path == "/v2/positions":
            return 200, [{"symbol": s, "qty": str(int(q)), "side": "long" if q > 0 else "short",
                          "current_price": str(sum(self.quotes[s]) / 2), "asset_class": "us_equity"}
                         for s, q in self.positions.items() if q]  # fmt: skip
        if parsed.path == "/v2/orders" and method == "GET":
            return 200, list(self.orders)
        if parsed.path == "/v2/orders" and method == "POST":
            if isinstance(self.next_post, Exception):
                err, self.next_post = self.next_post, None
                raise err
            if self.next_post is not None:
                reply, self.next_post = self.next_post, None
                return reply
            order = json.loads(body)
            bid, ask = self.quotes[order["symbol"]]
            buy = order["side"] == "buy"
            price = ask if buy else bid
            qty = float(order["qty"])
            self.positions[order["symbol"]] = self.positions.get(order["symbol"], 0) + (qty if buy else -qty)
            self.cash -= (1 if buy else -1) * qty * price
            row = {"id": f"ord-{len(self.orders) + 1}", "client_order_id": order["client_order_id"],
                   "symbol": order["symbol"], "side": order["side"], "qty": order["qty"],
                   "filled_qty": order["qty"], "filled_avg_price": str(price), "status": "filled",
                   "asset_class": "us_equity", "time_in_force": "day", "type": "limit"}  # fmt: skip
            self.orders.append(row)
            return 200, row
        return 404, {"message": "not found"}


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
    return PricedOrder(Intent("intent_abc", DAY, symbol, Side.BUY, qty, 50.0), "50.07")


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
    assert [(p.symbol, p.quantity) for p in snap.positions] == [("AAA", 10.0)]
    (o,) = snap.orders
    assert (o.text, o.state, o.filled_quantity) == ("intent_abc", OrderState.FILLED, 10.0)
    assert snap.cash == pytest.approx(100_000 - 10 * 50.02)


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

    engine = Engine(TwoNames(), b, StateStore(tmp_path / "s"), clock=clock)
    engine.initialise()
    report = engine.run_session()
    assert report.status == "traded" and report.guard == ["pre-trade clean", "post-trade clean"]
    assert server.positions == {"AAA": 80, "BBB": 33}
    clock.now += timedelta(days=1)
    assert engine.run_session().guard[0] == "pre-trade clean"

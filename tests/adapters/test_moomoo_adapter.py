from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from foundry_exec.adapters.moomoo import (
    PAGE_SIZE,
    US_MARKET,
    AdapterError,
    BrokerProtocolError,
    MoomooPaperAdapter,
    ToolRefusedError,
    TransientError,
    is_refusal,
)
from foundry_exec.core.broker import BrokerError
from foundry_exec.core.calendar import ET
from foundry_exec.core.types import OrderState

ORDER = {
    "acc_id": "paper-001",
    "market": 100,
    "symbol": "US.AAPL",
    "order_side": 1,
    "order_type": 1,
    "qty": "2",
    "price": "348.93",
    "order_trade_time_type": 1,
    "text": "intent_5c71fdf2b0a48a53eb8de096",
}


class Transport:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[str] = []

    def __call__(self, tool: str, arguments: dict[str, Any]) -> Any:
        self.calls.append(tool)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def adapter(transport: Transport, sleeps: list[float] | None = None) -> MoomooPaperAdapter:
    return MoomooPaperAdapter(
        transport,
        acc_id="paper-001",
        sleep=(sleeps.append if sleeps is not None else lambda _: None),
        clock=lambda: datetime(2026, 11, 24, 15, tzinfo=UTC),
    )


def ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"ret_code": 0, "ret_msg": "success", "data": data}


CASH = ok({"total_asset": "100259.587", "long_mv": "44793.603", "short_mv": "-29612.72"})


def test_reads_retry_transient_failures_with_backoff() -> None:
    sleeps: list[float] = []
    t = Transport(TransientError("reset"), TransientError("reset"), CASH)
    assert adapter(t, sleeps).cash() == Decimal("85078.704")
    assert sleeps == [0.5, 1.0] and len(t.calls) == 3


def test_reads_give_up_after_the_last_attempt() -> None:
    t = Transport(*(TransientError("down") for _ in range(3)))
    with pytest.raises(TransientError):
        adapter(t).cash()


@pytest.mark.parametrize(
    "failure", [TransientError("timeout"), TimeoutError("lost"), ValueError("x")]
)
def test_writes_are_sent_once_and_failures_are_uncertain(failure: Exception) -> None:
    t = Transport(failure, ok({"order_id": "1"}))
    result = adapter(t).place_limit_order(ORDER)
    assert result.status == "uncertain" and t.calls == ["sim_trade_input_order"]


def test_write_replies() -> None:
    assert (
        adapter(Transport(ok({"order_id": 3146970}))).place_limit_order(ORDER).order_id == "3146970"
    )
    refused = adapter(Transport({"ret_code": -1, "ret_msg": "backend business error"}))
    assert refused.place_limit_order(ORDER).status == "rejected_by_broker"
    assert adapter(Transport(ok({}))).place_limit_order(ORDER).status == "uncertain"
    assert adapter(Transport("garbage")).place_limit_order(ORDER).status == "uncertain"


@pytest.mark.parametrize(
    "change",
    [
        {"order_type": 2},  # market order
        {"order_trade_time_type": True},  # bool is not the integer 1
        {"market": 1},
        {"acc_id": "someone-else"},
        {"qty": 2},  # number, not a decimal string
        {"price": "-1"},
        {"text": "has space"},
        {"remark": "extra field"},
    ],
)
def test_order_shape_is_exact(change: dict[str, Any]) -> None:
    t = Transport()
    with pytest.raises(ToolRefusedError):
        adapter(t).place_limit_order({**ORDER, **change})
    assert t.calls == []


def test_forbidden_tools_are_refused_by_name() -> None:
    a = adapter(Transport())
    for tool in ("trading_order_place", "crypto_account_create_order", "sim_trade_modify_order"):
        with pytest.raises(ToolRefusedError):
            a._write_once(tool, {})
    with pytest.raises(ToolRefusedError):
        a._read("sim_trade_input_order", {})


def test_positions_fail_closed_on_unverified_shapes() -> None:
    good = {
        "symbol": "ZBRA",
        "qty": "-93",
        "cur_price": "318.416344",
        "mv": "-29612.72",
        "pstn_type": 1,
    }
    (position,) = adapter(Transport(ok({"positions": [good]}))).positions()
    assert position.quantity == -93 and position.price == Decimal("318.416344")
    for bad in (
        {**good, "pstn_type": 0},
        {**good, "pstn_type": 7},
        {**good, "mv": "-1"},
        {**good, "symbol": "zbra"},
    ):
        with pytest.raises(BrokerProtocolError):
            adapter(Transport(ok({"positions": [bad]}))).positions()


def test_cash_is_economic_cash() -> None:
    expected = Decimal("100259.587") - Decimal("44793.603") + Decimal("29612.72")
    assert adapter(Transport(CASH)).cash() == expected
    with pytest.raises(BrokerProtocolError):
        adapter(Transport({"ret_code": 1, "ret_msg": "no"})).cash()


def test_orders_map_codes_and_classify_unknown_ones() -> None:
    created = int(datetime(2026, 11, 24, 9, 40, tzinfo=ET).timestamp() * 1e6)
    row = {
        "order_id": "1",
        "text": "intent_a",
        "symbol": "AAPL",
        "side": 1,
        "qty": "2",
        "cum_qty": "2",
        "avg_fill_price": "348.57",
        "status": 4,
        "create_time": created,
    }
    partial = {**row, "order_id": "2", "cum_qty": "1", "status": 11}
    pending = {**row, "order_id": "3", "cum_qty": "0", "avg_fill_price": "0", "status": 12}
    old = {**row, "order_id": "4", "create_time": created - 86_400_000_000}
    orders = adapter(Transport(ok({"orders": [row, partial, pending, old]}))).orders(
        date(2026, 11, 24)
    )
    assert [(o.order_id, o.state) for o in orders] == [
        ("1", OrderState.FILLED),
        ("2", OrderState.PARTIAL),
        ("3", OrderState.UNKNOWN_UNFILLED),
    ]
    with pytest.raises(BrokerProtocolError):
        adapter(Transport(ok({"orders": [{**row, "cum_qty": "1"}]}))).orders(date(2026, 11, 24))


# -- ret_code on writes: only known refusals are definitive ---------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("backend business error", "rejected_by_broker"),  # observed live, 2026-11-24
        ("Insufficient buying power", "rejected_by_broker"),
        ("Market is closed", "rejected_by_broker"),
        ("Request timeout", "uncertain"),  # the order may exist
        ("gateway error", "uncertain"),
        ("Insufficient buying power (request timed out)", "uncertain"),  # unclear wins
        ("some message nobody has seen", "uncertain"),
        ("", "uncertain"),
        (None, "uncertain"),
    ],
)
def test_nonzero_ret_code_is_uncertain_unless_a_known_refusal(
    message: str | None, expected: str
) -> None:
    t = Transport({"ret_code": -1, "ret_msg": message})
    result = adapter(t).place_limit_order(ORDER)
    assert result.status == expected and t.calls == ["sim_trade_input_order"]
    assert result.order_id is None and "ret_code -1" in result.message
    assert is_refusal(message) is (expected == "rejected_by_broker")


# -- reads: every failure is a BrokerError ------------------------------------------


@pytest.mark.parametrize(
    "failure", [TimeoutError("read timed out"), ConnectionError("refused"), RuntimeError("mcp")]
)
def test_any_transport_failure_on_a_read_is_a_broker_error(failure: Exception) -> None:
    t = Transport(failure)
    with pytest.raises(AdapterError, match=type(failure).__name__) as raised:
        adapter(t).cash()
    assert isinstance(raised.value, BrokerError) and raised.value.__cause__ is failure
    assert t.calls == ["sim_trade_cash_info"]  # only TransientError is retried


# -- order-history paging fails closed -------------------------------------------------


def _row(order_id: int) -> dict[str, Any]:
    created = datetime(2026, 11, 24, 15, tzinfo=UTC)
    return {
        "order_id": str(order_id),
        "text": f"intent_{order_id}",
        "symbol": "US.AAPL",
        "side": 1,
        "qty": "1",
        "cum_qty": "0",
        "avg_fill_price": "0",
        "status": 2,
        "create_time": int(created.timestamp() * 1e6),
    }


def _page(rows: list[dict[str, Any]], pagination: Any = "absent") -> dict[str, Any]:
    reply = ok({"orders": rows})
    if pagination != "absent":
        reply["pagination"] = pagination
    return reply


SESSION = date(2026, 11, 24)


def test_order_history_reads_every_page() -> None:
    t = Transport(
        _page([_row(1), _row(2)], {"has_more": True, "next_key": "k2"}),
        _page([_row(3)], {"has_more": False}),
    )
    assert [o.order_id for o in adapter(t).orders(SESSION)] == ["1", "2", "3"]


@pytest.mark.parametrize(
    ("pages", "message"),
    [
        ([_page([_row(1), _row(2)], {"has_more": 1, "next_key": "k2"})], "has_more must be"),
        ([_page([_row(1)], {"has_more": "false"})], "has_more must be"),
        ([_page([_row(1)], ["not", "an", "object"])], "pagination must be an object"),
        ([_page([_row(1)], {"has_more": True})], "has_more without a next_key"),
        ([_page([_row(n) for n in range(PAGE_SIZE)])], "full order-history page"),
        (
            [
                _page([_row(1), _row(2)], {"has_more": True, "next_key": "k2"}),
                _page([_row(2)], {"has_more": False}),
            ],
            "repeat an order",
        ),
    ],
)
def test_order_history_paging_fails_closed(pages: list[Any], message: str) -> None:
    with pytest.raises(BrokerProtocolError, match=message):
        adapter(Transport(*pages)).orders(SESSION)


def test_open_orders_from_the_lookback_are_kept_finished_ones_are_not() -> None:
    earlier = datetime(2026, 11, 20, 15, tzinfo=UTC)
    resting = {**_row(7), "create_time": int(earlier.timestamp() * 1e6)}
    finished = {**resting, "order_id": "8", "status": 4, "cum_qty": "1", "avg_fill_price": "9"}
    t = Transport(_page([resting, finished, _row(9)], {"has_more": False}))
    assert [o.order_id for o in adapter(t).orders(SESSION)] == ["7", "9"]


def test_market_is_pinned_to_the_us() -> None:
    for market in (1, 200, "100", True):
        with pytest.raises(ValueError, match="US"):
            MoomooPaperAdapter(Transport(), acc_id="paper-001", market=market)  # type: ignore[arg-type]
    assert MoomooPaperAdapter(Transport(), acc_id="paper-001").market == US_MARKET == 100

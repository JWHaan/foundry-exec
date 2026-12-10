"""Moomoo adapter: paper tools only, quotes over MCP, cancel, and consistent snapshots."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from foundry_exec import Engine, open_state_folder
from foundry_exec.adapters import moomoo
from foundry_exec.adapters.moomoo import (
    READ_TOOLS,
    WRITE_TOOLS,
    AdapterError,
    BrokerProtocolError,
    MoomooPaperAdapter,
    MoomooPaperBroker,
    ToolRefusedError,
    TransientError,
)
from foundry_exec.core.broker import BrokerError
from foundry_exec.core.calendar import ET
from foundry_exec.core.simulated import ManualClock
from foundry_exec.core.types import Intent, OrderState, PricedOrder, Side
from foundry_exec.core.types import SubmitStatus as Status
from foundry_exec.testing.broker_conformance import run_broker_conformance
from tests.conformance.broker_harnesses import MoomooHarness
from tests.fakes.fake_moomoo import FakeMoomoo

DAY = date(2026, 12, 7)
#: Every real-money, crypto and modification tool the Moomoo MCP server exposes (as
#: listed in Foundry's agent register), plus a few plausible future names.
DANGEROUS = (
    "trading_order_place",
    "trading_order_replace",
    "trading_order_cancel",
    "trading_order_confirm",
    "sim_trade_modify_order",
    "crypto_account_create_order",
    "crypto_account_cancel_order",
    "crypto_account_modify_order",
    "trading_transfer_funds",
    "sim_trade_replace_order",
)


def make(**fake: Any) -> tuple[MoomooPaperBroker, FakeMoomoo, ManualClock]:
    clock = ManualClock(datetime.combine(DAY, time(10, 0), ET))
    mcp = FakeMoomoo(
        acc_id="paper-001",
        clock=clock,
        cash=Decimal("100000"),
        quotes={"AAA": (Decimal("49.98"), Decimal("50.02")), "BBB": ("119.95", "120.05")},
        **fake,
    )
    broker = MoomooPaperBroker.from_call_tool(mcp, acc_id="paper-001", clock=clock)
    return broker, mcp, clock


def order(iid: str = "intent_a", symbol: str = "AAA", limit: str = "40.00") -> PricedOrder:
    return PricedOrder(Intent(iid, DAY, symbol, Side.BUY, 5, Decimal("50")), limit)


# -- paper tools only ---------------------------------------------------------------


def test_allowlists_hold_only_paper_and_quote_tools() -> None:
    assert all(t.startswith("sim_trade_") for t in WRITE_TOOLS)
    assert WRITE_TOOLS == {"sim_trade_input_order", "sim_trade_cancel_order"}
    for tool in READ_TOOLS | WRITE_TOOLS:
        assert tool.startswith(("sim_trade_", "quote_")), tool
        assert not re.search(r"trading_|crypto_|modify|replace", tool), tool
    assert not set(DANGEROUS) & (READ_TOOLS | WRITE_TOOLS)


@pytest.mark.parametrize("tool", DANGEROUS)
def test_dangerous_tools_are_refused_at_every_entry_point(tool: str) -> None:
    broker, mcp, _ = make()
    mcp.calls.clear()
    for call in (broker.adapter._call_checked, broker.adapter._read, broker.adapter._write_once):
        with pytest.raises(ToolRefusedError):
            call(tool, {})
    assert mcp.calls == []


def test_widening_the_allowlist_fails_the_import_time_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(moomoo, "WRITE_TOOLS", WRITE_TOOLS | {"trading_order_place"})
    with pytest.raises(RuntimeError, match="trading_order_place"):
        moomoo._check_allowlists()
    monkeypatch.setattr(moomoo, "WRITE_TOOLS", WRITE_TOOLS | {"quote_order_book"})
    with pytest.raises(RuntimeError):
        moomoo._check_allowlists()


def test_a_full_conformance_run_and_session_only_call_allowed_tools(tmp_path: Path) -> None:
    fakes: list[FakeMoomoo] = []

    class Recording(MoomooHarness):
        def __init__(self) -> None:
            super().__init__()
            fakes.append(self.mcp)

    run_broker_conformance(Recording)
    seen = [name for fake in fakes for name, _ in fake.calls]

    broker, mcp, clock = make()

    class TwoNames:
        name = "two"
        universe = ("AAA", "BBB")

        def target_weights(self, ctx: Any) -> dict[str, float]:
            return {"AAA": 0.04, "BBB": 0.04}

    claims, state = open_state_folder(tmp_path / "s", clock=clock)
    engine = Engine(TwoNames(), broker, claims, state, clock=clock)
    engine.initialise()
    assert engine.run_session().status == "traded"
    seen.extend(name for name, _ in mcp.calls)
    assert seen and set(seen) <= READ_TOOLS | WRITE_TOOLS
    assert not any(re.match(r"trading_|crypto_", name) for name in seen)
    assert "quote_market_snapshot" in seen  # quotes came over MCP


def test_adapter_errors_are_broker_errors() -> None:
    for error in (AdapterError, BrokerProtocolError, ToolRefusedError, TransientError):
        assert issubclass(error, BrokerError)


def test_an_order_refused_locally_is_never_sent() -> None:
    broker, mcp, _ = make()
    mcp.calls.clear()
    result = broker.place(order(iid="has space"))
    assert result.status is Status.REJECTED_BY_BROKER and "before sending" in result.message
    assert mcp.calls == []


def test_market_must_match_the_adapter() -> None:
    _, mcp, clock = make()
    adapter = MoomooPaperAdapter(mcp, acc_id="paper-001", clock=clock)
    with pytest.raises(ValueError, match="market"):
        MoomooPaperBroker(adapter, market=1)
    assert MoomooPaperBroker(adapter, market=100).market == 100


# -- quotes ---------------------------------------------------------------------------


def test_quotes_come_from_the_market_snapshot_tool_with_broker_timestamps() -> None:
    broker, mcp, clock = make()
    mcp.calls.clear()
    quotes = broker.quotes(["BBB", "AAA", "ZZZZ"])
    assert set(quotes) == {"AAA", "BBB"}
    assert quotes["AAA"].bid == Decimal("49.98") and quotes["AAA"].ask == Decimal("50.02")
    assert quotes["AAA"].at == clock().astimezone(UTC).replace(microsecond=0)
    assert mcp.calls == [("quote_market_snapshot", {"code_list": ["US.AAA", "US.BBB", "US.ZZZZ"]})]


def test_symbols_that_are_not_plain_tickers_are_never_sent() -> None:
    broker, mcp, _ = make()
    mcp.calls.clear()
    assert broker.quotes(["aapl", "US.AAA", "A B", ""]) == {}
    assert mcp.calls == []


@pytest.mark.parametrize(
    "change",
    [
        {"suspension": True},
        {"bid_price": 0},
        {"ask_price": "n/a"},
        {"update_time": "1765119600000"},  # a string, not an integer
        {"update_time": None},
        {"code": "HK.00700"},
        {"code": "US.BBB"},  # not what was asked for
    ],
)
def test_bad_quote_rows_are_omitted_not_guessed(change: dict[str, Any]) -> None:
    broker, mcp, _ = make()
    row = {
        "code": "US.AAA",
        "bid_price": 49.98,
        "ask_price": "50.02",
        "update_time": 1_765_119_600_000,
        "suspension": False,
    }
    mcp._quote_market_snapshot = lambda args: mcp._ok({"snapshot_list": [{**row, **change}]})  # type: ignore[method-assign]
    assert broker.quotes(["AAA"]) == {}


def test_a_failed_quote_call_raises_broker_error() -> None:
    broker, mcp, _ = make()
    mcp.fail_next_read = True
    with pytest.raises(BrokerError):
        broker.quotes(["AAA"])


@pytest.mark.parametrize("error", [TimeoutError("read timed out"), OSError("socket closed")])
def test_a_transport_that_raises_on_a_read_gives_broker_error(error: Exception) -> None:
    broker, mcp, _ = make()
    for read in (lambda: broker.snapshot(DAY), lambda: broker.quotes(["AAA"])):
        mcp.raise_next_read = error
        with pytest.raises(BrokerError):
            read()
    assert broker.snapshot(DAY).account_id == "paper-001"  # and the next read works


def test_an_order_created_before_an_error_reply_is_uncertain_and_found() -> None:
    broker, mcp, _ = make()
    mcp.lose_next = "error_after_create"  # ret_code -1 "Request timeout", order exists
    result = broker.place(order("intent_lost", limit="60.00"))
    assert result.status is Status.UNCERTAIN and "Request timeout" in result.message
    (found,) = broker.snapshot(DAY).orders
    assert found.client_tag == "intent_lost"
    assert mcp.tool_calls("sim_trade_input_order") == 1


def test_quote_source_overrides_the_mcp_quotes() -> None:
    _, mcp, clock = make()
    adapter = MoomooPaperAdapter(mcp, acc_id="paper-001", clock=clock)
    broker = MoomooPaperBroker(adapter, lambda symbols: {})
    mcp.calls.clear()
    assert broker.quotes(["AAA"]) == {}
    assert mcp.calls == []


# -- cancel ---------------------------------------------------------------------------


def test_cancel_sends_one_paper_cancel_for_this_account() -> None:
    broker, mcp, _ = make()
    placed = broker.place(order())
    assert placed.status is Status.SUBMITTED and placed.broker_order_id
    mcp.calls.clear()
    result = broker.cancel(placed.broker_order_id)
    assert result.status is Status.SUBMITTED
    assert mcp.calls == [
        (
            "sim_trade_cancel_order",
            {"acc_id": "paper-001", "market": 100, "order_id": placed.broker_order_id},
        )
    ]
    (o,) = broker.snapshot(DAY).orders
    assert o.state is OrderState.CANCELLED


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"ret_code": -1, "ret_msg": "order cannot be cancelled"}, Status.REJECTED_BY_BROKER),
        ({"ret_code": 0, "ret_msg": "success", "data": {}}, Status.UNCERTAIN),
        ("garbage", Status.UNCERTAIN),
        (TimeoutError("lost"), Status.UNCERTAIN),
    ],
)
def test_cancel_outcomes_never_guess(reply: Any, expected: Status) -> None:
    broker, mcp, _ = make()
    calls: list[str] = []

    def answer(args: dict[str, Any]) -> Any:
        calls.append("cancel")
        if isinstance(reply, Exception):
            raise reply
        return reply

    mcp._sim_trade_cancel_order = answer  # type: ignore[method-assign]
    result = broker.cancel("3146970")
    assert result.status is expected and result.broker_order_id == "3146970"
    assert calls == ["cancel"]


def test_cancel_with_an_empty_id_sends_nothing() -> None:
    broker, mcp, _ = make()
    mcp.calls.clear()
    assert broker.cancel("  ").status is Status.REJECTED_BY_BROKER
    assert mcp.calls == []


# -- snapshots -----------------------------------------------------------------------


def test_snapshot_rereads_when_a_fill_lands_mid_read() -> None:
    broker, mcp, _ = make()
    placed = broker.place(order())
    original = mcp._sim_trade_cash_info
    landed: list[bool] = []

    def fill_then_read(args: dict[str, Any]) -> Any:
        if not landed:
            landed.append(True)
            mcp.fill(placed.broker_order_id)  # type: ignore[arg-type]
        return original(args)

    mcp._sim_trade_cash_info = fill_then_read  # type: ignore[method-assign]
    snap = broker.snapshot(DAY)
    assert snap.position("AAA") == 5 and snap.orders[0].state is OrderState.FILLED
    assert snap.cash == Decimal("100000") - 5 * Decimal("40.00") - Decimal("0.99")


def test_snapshot_gives_up_if_orders_never_settle() -> None:
    broker, mcp, _ = make()
    broker.place(order())
    original = mcp._sim_trade_history_order_list
    codes = iter(range(20, 40))

    def changing(args: dict[str, Any]) -> Any:
        reply = original(args)
        for row in reply["data"]["orders"]:
            row["status"] = next(codes)
        return reply

    mcp._sim_trade_history_order_list = changing  # type: ignore[method-assign]
    with pytest.raises(BrokerError, match="kept changing"):
        broker.snapshot(DAY)


def test_out_of_range_order_rows_fail_the_read() -> None:
    broker, mcp, _ = make()
    broker.place(order())
    mcp.orders[0]["create_time"] = 10**30
    mcp._sim_trade_history_order_list = lambda args: mcp._ok({"orders": mcp.orders})  # type: ignore[method-assign]
    with pytest.raises(BrokerError):
        broker.snapshot(DAY)

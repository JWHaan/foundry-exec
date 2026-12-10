"""Replay of decision 2026-11-21: classify unverified broker status codes from fill
quantities, never guess.

On 11-20 an order status code nobody had verified raised inside the order-history read
and crashed S8, which suspended the strategy. Moomoo's paper API had been observed to
report codes 2 (working), 4 (filled) and 5 (cancelled); it then sent 3, 6 and 9. The
numbers below are the ones in Foundry's regression tests (``tests/broker/test_reader.py``
and ``tests/broker/test_reconcile.py``).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from foundry_exec.core.calendar import us_equities
from foundry_exec.core.claims import ClaimRecord
from foundry_exec.core.recon import BreakType, LedgerState, reconcile
from foundry_exec.core.status import classify_status
from foundry_exec.core.types import BrokerOrder, BrokerSnapshot, OrderState, Position, Side
from tests.invariants.helpers import at, world

#: The codes Foundry had verified against the Moomoo paper account.
OBSERVED = {"2": OrderState.WORKING, "4": OrderState.FILLED, "5": OrderState.CANCELLED}
SESSION = date(2026, 11, 18)
NOW = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)
CAL = us_equities()


def _order(
    intent: str, symbol: str, code: object, qty: str, filled: str, price: str | None
) -> BrokerOrder:
    return BrokerOrder(
        order_id=f"B-{symbol}",
        client_tag=intent,
        symbol=symbol,
        side=Side.BUY,
        qty=Decimal(qty),
        filled_qty=Decimal(filled),
        avg_fill_price=None if price is None else Decimal(price),
        raw_status=str(code),
        state=classify_status(code, qty, filled, OBSERVED),
    )


def _two_intents() -> LedgerState:
    claims = (
        ClaimRecord("intent_aapl", SESSION, "paper-001", "AAPL", Side.BUY, 4, Decimal(250), NOW),
        ClaimRecord("intent_msft", SESSION, "paper-001", "MSFT", Side.BUY, 3, Decimal(300), NOW),
    )
    return LedgerState(
        account_id="paper-001",
        baseline_positions=(),
        baseline_cash=Decimal(10000),
        baseline_at=NOW - timedelta(hours=1),
        claims=claims,
    )


def _snapshot(cash: str, positions: tuple[Position, ...], *orders: BrokerOrder) -> BrokerSnapshot:
    return BrokerSnapshot(
        "paper-001", SESSION, NOW + timedelta(minutes=2), Decimal(cash), positions, orders
    )


def test_incident_2026_11_21_unknown_status_classified_from_fills(tmp_path: Path) -> None:
    # The unverified codes, classified from qty and cum_qty alone (never raising).
    assert classify_status(3, "1", "1", OBSERVED) is OrderState.FILLED
    assert classify_status(3, "3", "1", OBSERVED) is OrderState.PARTIAL
    assert classify_status(9, "3", "2", OBSERVED) is OrderState.PARTIAL
    assert classify_status(6, "3", "0", OBSERVED) is OrderState.UNKNOWN_UNFILLED
    assert classify_status(4, "3", "3", OBSERVED) is OrderState.FILLED  # verified code
    assert classify_status(4, "3", "2", OBSERVED) is OrderState.PARTIAL  # fills disagree
    for code in (None, "", "status:12", 12.5, object()):
        assert classify_status(code, "3", "0", OBSERVED) is OrderState.UNKNOWN_UNFILLED

    # An unknown code with no fill beside a filled order reconciles clean: it is neither
    # a missing fill nor assumed cancelled.
    aapl_filled = _order("intent_aapl", "AAPL", 4, "4", "4", "250")
    msft_unknown = _order("intent_msft", "MSFT", 6, "3", "0", None)
    assert msft_unknown.state is OrderState.UNKNOWN_UNFILLED
    recon = reconcile(
        _two_intents(),
        _snapshot("9000", (Position("AAPL", 4, 250),), aapl_filled, msft_unknown),
        NOW + timedelta(minutes=30),
        calendar=CAL,
    )
    assert recon.clean and recon.breaks == ()

    # A partial fill under an unknown code is reflected in positions and cash.
    msft_partial = _order("intent_msft", "MSFT", 9, "3", "2", "300")
    assert msft_partial.state is OrderState.PARTIAL
    positions = (Position("AAPL", 4, 250), Position("MSFT", 2, 300))
    assert reconcile(
        _two_intents(), _snapshot("8400", positions, aapl_filled, msft_partial), NOW, calendar=CAL
    ).clean
    missing = reconcile(
        _two_intents(),
        _snapshot("8400", (Position("AAPL", 4, 250),), aapl_filled, msft_partial),
        NOW,
        calendar=CAL,
    )
    assert BreakType.POSITION_MISMATCH in {b.type for b in missing.breaks}

    # Malformed rows under unverified codes still fail closed (a break, never a guess).
    for bad in (
        _order("intent_msft", "MSFT", 3, "1", "2", "351.994"),  # overfill
        _order("intent_msft", "MSFT", 6, "3", "3", None),  # full fill with no price
        _order("intent_msft", "MSFT", 9, "3", "1", "0"),  # a fill price must be positive
    ):
        recon = reconcile(
            _two_intents(),
            _snapshot("9000", (Position("AAPL", 4, 250),), aapl_filled, bad),
            NOW,
            calendar=CAL,
        )
        assert BreakType.ORDER_ORPHAN in {b.type for b in recon.breaks}, bad

    # Through the engine: an unknown code no longer crashes anything. The filled order
    # counts as filled; the unfilled one blocks new orders without halting, and after
    # the close it is still treated as open: never assumed cancelled, so a break.
    w = world(tmp_path)
    w.broker.unknown_status("AAA", "3")
    w.broker.hold("BBB")
    w.broker.unknown_status("BBB", "6")
    report = w.engine.run_session()
    assert report.guard == ["pre-trade clean", "post-trade clean"]
    w.clock.advance(timedelta(minutes=5))
    assert w.engine.run_session().reason == "orders from this session are still open"
    assert w.engine.status().status.value == "ACTIVE"
    w.broker.close_session()
    w.clock.set(at(w.clock().date(), 16, 30))
    assert w.engine.end_of_day().value == "suspend"
    assert "still open (unknown_unfilled) after its session closed" in w.engine.status().reason

"""Replay of incident 2026-11-20 (Fri): batch crash, no orders placed.

The 07:20 ET cycle placed nothing. Three separate faults (docs/incidents in Foundry):

1. Planned quantities were merged into the "held" set, so the dotted class share BF.B
   passed the universe check and entered the plan (fix ``cbbc051a``).
2. ``intent_BF.B`` failed the execution contract and took the whole batch down with it
   (fixes ``48a0abb6``, ``a8b47740``: per-order contract, overflow and arithmetic
   isolation).
3. Broker cash in cents was not rounded consistently, so reconciliation broke
   (fix ``2d22c6b2``). (The unverified status code is replayed in the 11-21 file.)
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from foundry_exec.core.calendar import us_equities
from foundry_exec.core.claims import ClaimRecord
from foundry_exec.core.gate import intent_id
from foundry_exec.core.recon import (
    BreakType,
    LedgerState,
    cash_rounding_allowance,
    reconcile,
)
from foundry_exec.core.review import APPROVE
from foundry_exec.core.strategy import StrategyContext
from foundry_exec.core.types import (
    BrokerOrder,
    BrokerSnapshot,
    Intent,
    OrderState,
    Position,
    PricedOrder,
    Side,
    SubmitResult,
    SubmitStatus,
)
from tests.invariants.helpers import Targets, at, world

FRI = date(2026, 11, 20)
CAL = us_equities()
PRICES = {"NEWCO": 20, "AAPL": 230, "MSFT": 410, "BF.B": 30, "BRK.B": 480}


def test_incident_2026_11_20_dotted_symbol_cannot_enter_via_plan(tmp_path: Path) -> None:
    # Eligible universe: NEWCO, AAPL, MSFT. BF.B and BRK.B are neither eligible nor held.
    universe = ("AAPL", "MSFT", "NEWCO")

    def planner(ctx: StrategyContext) -> dict[str, float]:
        return {"NEWCO": 0.03, "AAPL": 0.03, "BF.B": 0.03}

    w = world(tmp_path, Targets(planner, universe), prices=PRICES, start=at(FRI, 9, 35))
    report = w.engine.run_session()
    assert report.status == "strategy_error" and "BF.B" in report.reason
    assert w.broker.place_calls == [] and w.engine.status().status.value == "ACTIVE"

    # Planned quantities never count as "held": the gate refuses to plan BF.B even when
    # a planned quantity for it exists, because the tradable set is fixed beforehand.
    tradable = frozenset(universe) | w.broker.snapshot(FRI).held_symbols()
    plan = w.engine.gate.plan(
        session=FRI,
        targets={"NEWCO": 0.03, "BF.B": 0.03, "BRK.B": 0.02},
        positions={},
        prices={s: Decimal(str(p)) for s, p in PRICES.items()},
        book_value=Decimal(100000),
        judgment=APPROVE,
        tradable=tradable,
    )
    assert [i.symbol for i in plan.intents] == ["NEWCO"]
    assert plan.rejected == {"BF.B": "outside_universe", "BRK.B": "outside_universe"}

    # A dotted class share that IS held stays tradable, so it can always be exited.
    held = world(
        tmp_path / "held",
        Targets({"NEWCO": 0.03}, universe),
        prices=PRICES,
        positions={"BF.B": 5},
        start=at(FRI, 9, 35),
    )
    report = held.engine.run_session()
    assert report.status == "traded", report.summary()
    assert held.broker.positions["BF.B"] == 0
    bf = next(c for c in held.claims.claims(FRI) if c.symbol == "BF.B")
    assert (bf.side, bf.quantity) == (Side.SELL, 5)


def test_incident_2026_11_20_one_bad_order_does_not_fail_batch(tmp_path: Path) -> None:
    universe = ("AAPL", "BF.B", "MSFT", "NEWCO")
    w = world(
        tmp_path,
        Targets({s: 0.03 for s in universe}, universe),
        prices=PRICES,
        start=at(FRI, 9, 35),
    )
    place = w.broker.place

    def executor(order: PricedOrder) -> SubmitResult:
        if order.symbol == "BF.B":  # intent_BF.B fails the execution contract
            raise ValueError("execution contract: symbol US.BF.B not accepted")
        return place(order)

    w.broker.place = executor  # type: ignore[method-assign]
    report = w.engine.run_session()
    assert report.status == "traded"
    assert set(w.broker.positions) == {"AAPL", "MSFT", "NEWCO"}
    statuses = {o.symbol: o.result.status for o in report.outcomes.values() if o.result}
    assert statuses == {
        "AAPL": SubmitStatus.SUBMITTED,
        "MSFT": SubmitStatus.SUBMITTED,
        "NEWCO": SubmitStatus.SUBMITTED,
        "BF.B": SubmitStatus.UNCERTAIN,  # recorded, never retried
    }
    assert report.guard[-1] == "post-trade clean"

    # Overflow and arithmetic isolation inside the gate: poisoned numbers reject only
    # their own order.
    gate = w.engine.gate
    plan = gate.plan(
        session=FRI,
        targets={"AAPL": 0.03, "MSFT": 1e308, "NEWCO": 0.03, "BF.B": 0.03},
        positions={"AAPL": 0},
        prices={
            "AAPL": Decimal(230),
            "MSFT": Decimal("1e-30"),
            "NEWCO": Decimal("Infinity"),
            "BF.B": Decimal("sNaN"),
        },
        book_value=Decimal(100000),
        judgment=APPROVE,
        tradable=universe,
    )
    assert "AAPL" in {i.symbol for i in plan.intents}
    assert {"NEWCO", "BF.B"} <= set(plan.rejected)
    huge = next((i for i in plan.intents if i.symbol == "MSFT"), None)
    checked = gate.risk_check(
        [i for i in plan.intents if i.symbol in ("AAPL", "MSFT")],
        positions={},
        prices={"AAPL": Decimal(230), "MSFT": Decimal("1e-30")},
        book_value=Decimal(100000),
    )
    assert [i.symbol for i in checked.allowed] == ["AAPL"]
    if huge is not None:
        assert checked.rejected[huge.intent_id] in ("min_price", "max_order_notional")

    # Execution: an order that cannot even be claimed (zero quantity) is skipped alone.
    session = FRI
    good = Intent(
        intent_id(session, "invariants", "AAPL", Side.BUY, 2), session, "AAPL", Side.BUY, 2, 230
    )
    empty = Intent("intent_BF.B", session, "BF.B", Side.BUY, 0, 30)
    outcomes = gate.execute(
        [PricedOrder(empty, Decimal("30.05")), PricedOrder(good, Decimal("231"))], w.broker.place
    )
    assert outcomes["intent_BF.B"].sent is False
    assert outcomes[good.intent_id].sent is True


def _ledger_one_fill(cash: str) -> tuple[LedgerState, BrokerSnapshot]:
    """Foundry's regression numbers: 10,000 cash, 2 AAPL bought at 250."""

    now = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
    claim = ClaimRecord("intent_aapl", FRI, "paper-001", "AAPL", Side.BUY, 2, Decimal(250), now)
    ledger = LedgerState(
        account_id="paper-001",
        baseline_positions=(),
        baseline_cash=Decimal(10000),
        baseline_at=now - timedelta(hours=1),
        claims=(claim,),
    )
    order = BrokerOrder(
        "B1",
        "intent_aapl",
        "AAPL",
        Side.BUY,
        Decimal(2),
        Decimal(2),
        Decimal(250),
        "filled",
        OrderState.FILLED,
    )
    snapshot = BrokerSnapshot(
        "paper-001",
        FRI,
        now + timedelta(minutes=1),
        Decimal(cash),
        (Position("AAPL", 2, 250),),
        (order,),
    )
    return ledger, snapshot


def test_incident_2026_11_20_cash_cent_rounding() -> None:
    now = datetime(2026, 11, 20, 15, 2, tzinfo=UTC)
    # Broker cash a fraction of a cent off the 9,500.00 projection: clean. (9,500.01
    # is the reading that broke under Foundry's old 1e-6 tolerance.)
    for cash in ("9500.01", "9500.004", "9499.996", "9500.02", "9499.976"):
        ledger, snapshot = _ledger_one_fill(cash)
        recon = reconcile(ledger, snapshot, now, calendar=CAL)
        assert recon.clean, (cash, recon.breaks)
    # A real drift is never forgiven.
    for cash in ("9500.50", "9499.97", "9500.03"):
        ledger, snapshot = _ledger_one_fill(cash)
        recon = reconcile(ledger, snapshot, now, calendar=CAL)
        assert [b.type for b in recon.breaks] == [BreakType.CASH_MISMATCH], cash
    # The allowance is a few cents and grows only with the number of fills.
    assert cash_rounding_allowance(0) == Decimal("0.02")
    assert cash_rounding_allowance(1) == Decimal("0.025")
    assert cash_rounding_allowance(10) == Decimal("0.07")

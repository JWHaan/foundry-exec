from datetime import date, datetime, time, timedelta

import pytest
from skills.skill_recon_guard import (
    ET,
    BreakType,
    BrokerOrder,
    BrokerState,
    CashAdjustment,
    Claim,
    Fill,
    LedgerConflictError,
    LedgerState,
    OrderState,
    Position,
    ReconGuard,
    SessionCalendar,
    Side,
    Verdict,
    financing_cap,
)

D24, D25, D27 = date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27)
CALENDAR = SessionCalendar({D24: time(16), D25: time(16), D27: time(13)})
GUARD = ReconGuard(CALENDAR)
#: The 11-27 incident, as recorded: last clean EOD 11-25 16:20, guard 11-27 07:33.
ANCHOR = datetime.combine(D25, time(16, 20), ET)
AT = datetime.combine(D27, time(7, 33), ET)
SHORT = Position("ZBRA", -93.0, 318.416344)  # 29,612.72 short
LONG = Position("TJX", 8.0, 146.4)
LEDGER_CASH = 85_084.523


def refused_claim(symbol: str) -> Claim:
    return Claim(
        f"intent_{symbol}", symbol, Side.SELL, 10, D24, datetime(2026, 11, 24, 9, 40, tzinfo=ET)
    )


def ledger(**kw: object) -> LedgerState:
    base = {
        "account": "acc",
        "baseline_positions": (SHORT, LONG),
        "baseline_cash": LEDGER_CASH,
        "baseline_at": ANCHOR,
        "claims": tuple(refused_claim(s) for s in ("BXP", "CPT", "ESS", "FRT")),
    }
    return LedgerState(**{**base, **kw})  # type: ignore[arg-type]


def broker(cash: float, *, orders: tuple[BrokerOrder, ...] = (), at: datetime = AT,
           positions: tuple[Position, ...] = (SHORT, LONG)) -> BrokerState:  # fmt: skip
    return BrokerState("acc", positions, orders, cash, at)


def test_replay_of_11_27_is_clean_with_one_financing_entry() -> None:
    result = GUARD.check(ledger(), broker(85_078.704), AT)
    assert result.verdict is Verdict.CLEAN, result.reconciliation.breaks
    (entry,) = result.adjustments
    assert entry.kind == "financing" and entry.key == "financing:2026-11-27"
    assert entry.amount == pytest.approx(5.819)
    assert entry.detail["days"] == 2
    assert entry.detail["cap"] == pytest.approx(
        financing_cap(29_612.72, 2, rate_cap=0.10, floor=0.5), abs=0.01
    )


def test_refused_claims_break_only_inside_their_own_session() -> None:
    during = datetime.combine(D24, time(10, 0), ET)  # 20 minutes after the claims
    result = GUARD.check(ledger(), broker(LEDGER_CASH, at=during), during)
    assert result.verdict is Verdict.SUSPEND
    assert {b.type for b in result.reconciliation.breaks} == {BreakType.FILL_MISSING}
    # After that session's close, and in every later session, they are quiet.
    for at in (datetime.combine(D24, time(16, 5), ET), AT):
        assert GUARD.check(ledger(), broker(LEDGER_CASH, at=at), at).verdict is Verdict.CLEAN


def test_claim_on_an_unlisted_date_expires_the_next_day() -> None:
    day = date(2026, 12, 1)
    claim = Claim("intent_x", "X", Side.BUY, 1, day, datetime(2026, 12, 1, 10, tzinfo=ET))
    lv = ledger(claims=(claim,))
    same_day = datetime(2026, 12, 1, 11, tzinfo=ET)
    next_day = datetime(2026, 12, 2, 7, tzinfo=ET)
    assert GUARD.check(lv, broker(LEDGER_CASH, at=same_day), same_day).verdict is Verdict.SUSPEND
    assert GUARD.check(lv, broker(LEDGER_CASH, at=next_day), next_day).verdict is Verdict.CLEAN


def test_drift_above_the_cap_suspends_and_records_nothing() -> None:
    cap = financing_cap(29_612.72, 2, rate_cap=0.10, floor=0.5)
    result = GUARD.check(ledger(), broker(LEDGER_CASH - cap - 0.10), AT)
    assert result.verdict is Verdict.SUSPEND and result.adjustments == ()


def test_only_one_financing_entry_per_day() -> None:
    first = GUARD.check(ledger(), broker(85_078.704), AT).adjustments[0]
    lv = ledger().with_adjustment(first)
    later = AT + timedelta(hours=1)
    assert GUARD.check(lv, broker(85_078.704, at=later), later).verdict is Verdict.CLEAN
    assert GUARD.check(lv, broker(85_077.0, at=later), later).verdict is Verdict.SUSPEND


def test_a_credit_is_accepted_as_a_negative_charge() -> None:
    result = GUARD.check(ledger(), broker(LEDGER_CASH + 3.0), AT)
    assert result.verdict is Verdict.CLEAN and result.adjustments[0].amount == pytest.approx(-3.0)


def test_an_unclaimed_broker_order_kills_and_blocks_inference() -> None:
    rogue = BrokerOrder("999", "", "AAPL", Side.BUY, 1)
    result = GUARD.check(ledger(), broker(85_078.704, orders=(rogue,)), AT)
    assert result.verdict is Verdict.KILL and result.adjustments == ()


def test_any_other_break_blocks_cash_inference() -> None:
    moved = (Position("ZBRA", -94.0, 318.416344), LONG)
    result = GUARD.check(ledger(), broker(85_078.704, positions=moved), AT)
    assert result.verdict is Verdict.SUSPEND and result.adjustments == ()


def filled_order(order_id: str, qty: float, price: float) -> tuple[Claim, BrokerOrder]:
    claim = Claim(f"intent_{order_id}", "AAPL", Side.BUY, qty, D27, AT - timedelta(minutes=5))
    order = BrokerOrder(
        order_id, claim.intent_id, "AAPL", Side.BUY, qty, qty, price, OrderState.FILLED
    )
    return claim, order


def test_fee_inferred_for_new_fills_within_cap() -> None:
    claim, order = filled_order("1", 2, 348.57)
    lv = LedgerState("acc", (), 1_000.0, ANCHOR, (claim,))
    cash = 1_000.0 - 2 * 348.57 - 0.99
    snap = BrokerState("acc", (Position("AAPL", 2),), (order,), cash, AT)
    result = GUARD.check(lv, snap, AT)
    assert result.verdict is Verdict.CLEAN
    assert result.adjustments[0].kind == "fee" and result.adjustments[0].amount == pytest.approx(
        0.99
    )
    # Too large for a fee, and a new fill rules out financing: it stays a break.
    snap = BrokerState("acc", (Position("AAPL", 2),), (order,), cash - 10, AT)
    assert GUARD.check(lv, snap, AT).verdict is Verdict.SUSPEND


def test_order_still_working_after_its_session_closes_is_an_orphan() -> None:
    claim = Claim("intent_w", "AAPL", Side.BUY, 1, D24, datetime(2026, 11, 24, 10, tzinfo=ET))
    order = BrokerOrder("7", "intent_w", "AAPL", Side.BUY, 1)
    after = datetime.combine(D24, time(16, 30), ET)
    lv = LedgerState("acc", (), 100.0, ANCHOR - timedelta(days=2), (claim,))
    result = GUARD.check(lv, BrokerState("acc", (), (order,), 100.0, after), after)
    assert [b.type for b in result.reconciliation.breaks] == [BreakType.ORDER_ORPHAN]


def test_stored_fill_from_an_earlier_session_still_counts() -> None:
    claim, _ = filled_order("1", 2, 348.57)
    fill = Fill("1", claim.intent_id, 2, 697.14, AT)
    lv = LedgerState("acc", (), 1_000.0, ANCHOR, (claim,), (fill,))
    later = AT + timedelta(days=3)
    snap = BrokerState("acc", (Position("AAPL", 2),), (), 1_000.0 - 697.14, later)
    assert GUARD.check(lv, snap, later).verdict is Verdict.CLEAN


def test_conflicting_adjustment_is_refused() -> None:
    first = CashAdjustment("financing", "financing:2026-11-27", 5.819, AT)
    lv = ledger().with_adjustment(first)
    assert lv.with_adjustment(first) is lv
    with pytest.raises(LedgerConflictError):
        lv.with_adjustment(CashAdjustment("financing", "financing:2026-11-27", 7.0, AT))

"""Reconciliation guard, ported from PR #1 to Decimal money and the new types."""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from foundry_exec.core.calendar import ET, us_equities
from foundry_exec.core.claims import ClaimRecord
from foundry_exec.core.recon import (
    CLAIM_GRACE,
    BreakType,
    CashAdjustment,
    Fill,
    LedgerConflictError,
    LedgerState,
    ReconGuard,
    Verdict,
    cash_rounding_allowance,
    explain,
    fee_cap,
    financing_cap,
    reconcile,
)
from foundry_exec.core.types import BrokerOrder, BrokerSnapshot, OrderState, Position, Side

D24, D25, D26, D27 = (date(2026, 11, d) for d in (24, 25, 26, 27))
CALENDAR = us_equities(holidays={D26}, early_closes={D27: time(13)})
GUARD = ReconGuard(CALENDAR)
#: The 11-27 incident, as recorded: last clean EOD 11-25 16:20, guard 11-27 07:33.
ANCHOR = datetime.combine(D25, time(16, 20), ET)
AT = datetime.combine(D27, time(7, 33), ET)
SHORT = Position("ZBRA", Decimal(-93), Decimal("318.416344"))  # 29,612.72 short
LONG = Position("TJX", Decimal(8), Decimal("146.4"))
LEDGER_CASH = Decimal("85084.523")


def claim(
    intent: str,
    symbol: str,
    qty: int = 10,
    side: Side = Side.SELL,
    session: date = D24,
    claimed_at: datetime | None = None,
) -> ClaimRecord:
    when = claimed_at or datetime.combine(session, time(9, 40), ET)
    return ClaimRecord(intent, session, "acc", symbol, side, qty, Decimal(1), when)


def refused() -> tuple[ClaimRecord, ...]:
    return tuple(claim(f"intent_{s}", s) for s in ("BXP", "CPT", "ESS", "FRT"))


def ledger(**kw: object) -> LedgerState:
    base: dict[str, object] = {
        "account_id": "acc",
        "baseline_positions": (SHORT, LONG),
        "baseline_cash": LEDGER_CASH,
        "baseline_at": ANCHOR,
        "claims": refused(),
    }
    return LedgerState(**{**base, **kw})  # type: ignore[arg-type]


def broker(
    cash: object,
    *,
    orders: tuple[BrokerOrder, ...] = (),
    when: datetime = AT,
    positions: tuple[Position, ...] = (SHORT, LONG),
) -> BrokerSnapshot:
    return BrokerSnapshot("acc", when.astimezone(ET).date(), when, cash, positions, orders)  # type: ignore[arg-type]


def order(
    oid: str,
    tag: str,
    symbol: str,
    qty: int,
    filled: int = 0,
    price: str | None = None,
    state: OrderState = OrderState.WORKING,
    side: Side = Side.BUY,
) -> BrokerOrder:
    avg = Decimal(price) if price else None
    return BrokerOrder(oid, tag, symbol, side, qty, filled, avg, state.value, state)  # type: ignore[arg-type]


def test_replay_of_11_27_is_clean_with_one_financing_entry() -> None:
    result = GUARD.check(ledger(), broker("85078.704"), AT)
    assert result.verdict is Verdict.CLEAN, result.reconciliation.breaks
    (entry,) = result.adjustments
    assert entry.kind == "financing" and entry.key == "financing:2026-11-27"
    assert entry.amount == Decimal("5.819")
    assert entry.detail["days"] == 2
    expected_cap = financing_cap(Decimal("29612.719992"), 2)
    assert abs(Decimal(str(entry.detail["cap"])) - expected_cap) < Decimal("0.01")


def test_refused_claims_break_only_inside_their_own_session() -> None:
    during = datetime.combine(D24, time(10, 0), ET)  # 20 minutes after the claims
    result = GUARD.check(ledger(), broker(LEDGER_CASH, when=during), during)
    assert result.verdict is Verdict.SUSPEND
    assert {b.type for b in result.reconciliation.breaks} == {BreakType.FILL_MISSING}
    # Refused claims recorded as such are quiet even inside their session.
    quiet = ledger(rejected_intents=frozenset(c.intent_id for c in refused()))
    assert GUARD.check(quiet, broker(LEDGER_CASH, when=during), during).verdict is Verdict.CLEAN
    # After that session's close, and in every later session, they are quiet.
    for when in (datetime.combine(D24, time(16, 5), ET), AT):
        assert GUARD.check(ledger(), broker(LEDGER_CASH, when=when), when).verdict is Verdict.CLEAN


def test_claim_within_grace_is_quiet() -> None:
    now = datetime.combine(D27, time(10, 0), ET)
    fresh = claim(
        "intent_new", "AAA", session=D27, claimed_at=now - CLAIM_GRACE + timedelta(seconds=1)
    )
    lv = ledger(claims=(fresh,))
    assert GUARD.check(lv, broker(LEDGER_CASH, when=now), now).verdict is Verdict.CLEAN
    late = now + timedelta(seconds=1)
    assert GUARD.check(lv, broker(LEDGER_CASH, when=late), late).verdict is Verdict.SUSPEND


def test_claim_on_a_non_session_date_expires_the_next_day() -> None:
    sat = date(2026, 12, 5)
    lv = ledger(claims=(claim("intent_x", "X", session=sat),))
    same_day, next_day = datetime.combine(sat, time(11), ET), datetime.combine(sat, time(23), ET)
    assert GUARD.check(lv, broker(LEDGER_CASH, when=same_day), same_day).verdict is Verdict.SUSPEND
    assert GUARD.check(lv, broker(LEDGER_CASH, when=next_day), next_day).verdict is Verdict.SUSPEND
    day_after = datetime.combine(date(2026, 12, 6), time(0, 1), ET)
    assert GUARD.check(lv, broker(LEDGER_CASH, when=day_after), day_after).verdict is Verdict.CLEAN


def test_drift_above_the_cap_suspends_and_records_nothing() -> None:
    cap = financing_cap(Decimal("29612.72"), 2)
    result = GUARD.check(ledger(), broker(LEDGER_CASH - cap - Decimal("0.10")), AT)
    assert result.verdict is Verdict.SUSPEND and result.adjustments == ()


def test_only_one_financing_entry_per_day() -> None:
    first = GUARD.check(ledger(), broker("85078.704"), AT).adjustments[0]
    lv = ledger().with_adjustment(first)
    later = AT + timedelta(hours=1)
    assert GUARD.check(lv, broker("85078.704", when=later), later).verdict is Verdict.CLEAN
    assert GUARD.check(lv, broker("85077.0", when=later), later).verdict is Verdict.SUSPEND


def test_a_credit_is_accepted_as_a_negative_charge() -> None:
    result = GUARD.check(ledger(), broker(LEDGER_CASH + 3), AT)
    assert result.verdict is Verdict.CLEAN and result.adjustments[0].amount == Decimal(-3)


def test_rounding_alone_is_clean_and_records_nothing() -> None:
    result = GUARD.check(ledger(), broker(LEDGER_CASH - Decimal("0.02")), AT)
    assert result.verdict is Verdict.CLEAN and result.adjustments == ()


def test_an_unclaimed_broker_order_kills_and_blocks_inference() -> None:
    rogue = order("999", "", "AAPL", 1)
    result = GUARD.check(ledger(), broker("85078.704", orders=(rogue,)), AT)
    assert result.verdict is Verdict.KILL and result.adjustments == ()
    foreign = order("998", "intent_from_someone_else", "AAPL", 1)
    assert GUARD.check(ledger(), broker(LEDGER_CASH, orders=(foreign,)), AT).verdict is Verdict.KILL


def test_any_other_break_blocks_cash_inference() -> None:
    moved = (Position("ZBRA", -94, SHORT.price), LONG)
    result = GUARD.check(ledger(), broker("85078.704", positions=moved), AT)
    assert result.verdict is Verdict.SUSPEND and result.adjustments == ()


def filled(oid: str, qty: int, price: str) -> tuple[ClaimRecord, BrokerOrder]:
    c = claim(f"intent_{oid}", "AAPL", qty, Side.BUY, D27, AT - timedelta(minutes=5))
    return c, order(oid, c.intent_id, "AAPL", qty, qty, price, OrderState.FILLED)


def test_fee_inferred_for_new_fills_within_cap() -> None:
    c, o = filled("1", 2, "348.57")
    lv = LedgerState("acc", (), Decimal(1000), ANCHOR, (c,))
    cash = Decimal(1000) - 2 * Decimal("348.57") - Decimal("0.99")
    snap = BrokerSnapshot("acc", D27, AT, cash, (Position("AAPL", 2),), (o,))
    result = GUARD.check(lv, snap, AT)
    assert result.verdict is Verdict.CLEAN
    fee, checkpoint = result.adjustments
    assert fee.kind == "fee" and fee.amount == Decimal("0.99")
    # The clean result also checkpoints the fill it checked, with no residual left.
    assert checkpoint.kind == "rounding" and checkpoint.amount == 0
    assert checkpoint.detail["covers"] == [["1", "2"]]
    assert [f.order_id for f in result.reconciliation.new_fills] == ["1"]
    # Too large for a fee, and a new fill rules out financing: it stays a break.
    snap = dataclasses.replace(snap, cash=cash - 10)
    assert GUARD.check(lv, snap, AT).verdict is Verdict.SUSPEND


def test_recorded_fee_is_not_inferred_again() -> None:
    c, o = filled("1", 2, "348.57")
    lv = LedgerState("acc", (), Decimal(1000), ANCHOR, (c,))
    cash = Decimal(1000) - 2 * Decimal("348.57") - Decimal("0.99")
    snap = BrokerSnapshot("acc", D27, AT, cash, (Position("AAPL", 2),), (o,))
    fee = GUARD.check(lv, snap, AT).adjustments[0]
    lv = lv.with_adjustment(fee)
    again = GUARD.check(lv, dataclasses.replace(snap, cash=cash - 1), AT)
    assert again.verdict is Verdict.SUSPEND and again.adjustments == ()


def test_working_order_after_its_session_closes_is_an_orphan() -> None:
    c = claim("intent_w", "AAPL", 1, Side.BUY, D24, datetime(2026, 11, 24, 10, tzinfo=ET))
    o = order("7", "intent_w", "AAPL", 1)
    after = datetime.combine(D24, time(16, 30), ET)
    lv = LedgerState("acc", (), Decimal(100), ANCHOR - timedelta(days=2), (c,))
    result = GUARD.check(lv, BrokerSnapshot("acc", D24, after, 100, (), (o,)), after)
    assert [b.type for b in result.reconciliation.breaks] == [BreakType.ORDER_ORPHAN]


def test_unknown_unfilled_order_after_close_is_a_break() -> None:
    # UNKNOWN_UNFILLED is treated as open (decision 2026-11-21): after its session
    # closed it is a break, never assumed expired.
    c = claim("intent_u", "AAPL", 1, Side.BUY, D24, datetime(2026, 11, 24, 10, tzinfo=ET))
    o = order("8", "intent_u", "AAPL", 1, state=OrderState.UNKNOWN_UNFILLED)
    after = datetime.combine(D24, time(16, 30), ET)
    lv = LedgerState("acc", (), Decimal(100), ANCHOR - timedelta(days=2), (c,))
    result = GUARD.check(lv, BrokerSnapshot("acc", D24, after, 100, (), (o,)), after)
    assert result.verdict is Verdict.SUSPEND
    assert [b.type for b in result.reconciliation.breaks] == [BreakType.ORDER_ORPHAN]
    assert "still open (unknown_unfilled)" in result.reconciliation.breaks[0].detail


def test_partial_fill_under_unknown_status_projects_position() -> None:
    c, _ = filled("2", 4, "250")
    o = order("2", c.intent_id, "AAPL", 4, 2, "250", OrderState.PARTIAL)
    lv = LedgerState("acc", (), Decimal(1000), ANCHOR, (c,))
    snap = BrokerSnapshot("acc", D27, AT, Decimal(500), (Position("AAPL", 2),), (o,))
    assert GUARD.check(lv, snap, AT).verdict is Verdict.CLEAN
    missing = dataclasses.replace(snap, positions=())
    assert GUARD.check(lv, missing, AT).verdict is Verdict.SUSPEND


def test_stored_fill_from_an_earlier_session_still_counts() -> None:
    c, _ = filled("1", 2, "348.57")
    fill = Fill("1", c.intent_id, 2, Decimal("697.14"), AT)
    lv = LedgerState("acc", (), Decimal(1000), ANCHOR, (c,), (fill,))
    later = AT + timedelta(days=3)
    snap = BrokerSnapshot("acc", later.date(), later, Decimal("302.86"), (Position("AAPL", 2),))
    assert GUARD.check(lv, snap, later).verdict is Verdict.CLEAN


@pytest.mark.parametrize(
    "bad",
    [
        {"symbol": "MSFT"},  # does not match the claim
        {"qty": Decimal(3)},
        {"filled_qty": Decimal(3)},  # more than ordered
        {"filled_qty": Decimal(2), "avg_fill_price": None},  # fill without a price
    ],
)
def test_order_inconsistent_with_its_claim_is_an_orphan(bad: dict[str, object]) -> None:
    c, o = filled("1", 2, "348.57")
    o = dataclasses.replace(o, **bad)  # type: ignore[arg-type]
    lv = LedgerState("acc", (), Decimal(1000), ANCHOR, (c,))
    snap = BrokerSnapshot("acc", D27, AT, Decimal(1000), (), (o,))
    breaks = {b.type for b in GUARD.check(lv, snap, AT).reconciliation.breaks}
    assert BreakType.ORDER_ORPHAN in breaks


def test_fill_going_backwards_is_an_orphan() -> None:
    c, o = filled("1", 2, "348.57")
    stored = Fill("1", c.intent_id, 2, Decimal("697.14"), AT)
    lv = LedgerState("acc", (), Decimal(1000), ANCHOR, (c,), (stored,))
    shrunk = dataclasses.replace(o, filled_qty=Decimal(1))
    snap = BrokerSnapshot("acc", D27, AT, Decimal("302.86"), (Position("AAPL", 2),), (shrunk,))
    result = reconcile(lv, snap, AT, calendar=CALENDAR)
    assert any("went backwards" in b.detail for b in result.breaks)


def test_conflicting_adjustment_is_refused() -> None:
    first = CashAdjustment("financing", "financing:2026-11-27", Decimal("5.819"), AT)
    lv = ledger().with_adjustment(first)
    assert lv.with_adjustment(first) is lv
    with pytest.raises(LedgerConflictError):
        lv.with_adjustment(CashAdjustment("financing", "financing:2026-11-27", 7, AT))


def test_cash_tolerance_has_no_knob() -> None:
    assert cash_rounding_allowance(0) == Decimal("0.02")
    assert cash_rounding_allowance(4) == Decimal("0.04")
    with pytest.raises(TypeError):
        ReconGuard(CALENDAR, cash_tolerance=Decimal(100))  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        ReconGuard(CALENDAR, claim_grace=CLAIM_GRACE + timedelta(seconds=1))


def test_caps() -> None:
    assert fee_cap(Decimal(100)) == Decimal(5)
    assert fee_cap(Decimal(10_000)) == Decimal(50)
    assert financing_cap(Decimal(0), 3) == Decimal("0.50")


def test_account_mismatch_and_duplicates_raise() -> None:
    with pytest.raises(ValueError):
        reconcile(
            ledger(),
            dataclasses.replace(broker(LEDGER_CASH), account_id="x"),
            AT,
            calendar=CALENDAR,
        )
    dup = ledger(claims=(*refused(), refused()[0]))
    with pytest.raises(ValueError):
        reconcile(dup, broker(LEDGER_CASH), AT, calendar=CALENDAR)


def test_explain_lists_breaks() -> None:
    text = explain(GUARD.check(ledger(), broker(LEDGER_CASH - 100), AT))
    assert text.startswith("verdict=suspend") and "cash_mismatch" in text

"""Reconcile before, after and at end of day; breaks halt; only a human resumes; cash
is forgiven only cent rounding, and fees and financing only within fixed caps."""

from __future__ import annotations

import dataclasses
import inspect
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from foundry_exec.core import recon
from foundry_exec.core.calendar import us_equities
from foundry_exec.core.claims import ClaimRecord
from foundry_exec.core.engine import Engine
from foundry_exec.core.gate import RiskLimits
from foundry_exec.core.recon import (
    CENT_ROUNDING_BASE,
    CENT_ROUNDING_PER_FILL,
    FEE_FLOOR,
    FEE_RATE,
    BreakType,
    LedgerState,
    ReconGuard,
    Verdict,
    cash_rounding_allowance,
    fee_cap,
    financing_cap,
    infer_fee,
    reconcile,
)
from foundry_exec.core.status import classify_status
from foundry_exec.core.store import EngineState, EngineStatus
from foundry_exec.core.types import (
    BrokerOrder,
    BrokerSnapshot,
    OrderState,
    Position,
    Side,
)
from tests.invariants.helpers import MON, TUE, Targets, World, at, world

CAL = us_equities()


def _traded(tmp_path: Path, **kw: object) -> World:
    w = world(tmp_path, **kw)  # type: ignore[arg-type]
    report = w.engine.run_session()
    assert report.status == "traded" and report.guard == ["pre-trade clean", "post-trade clean"]
    return w


def _halted_with_no_new_orders(w: World, status: EngineStatus) -> None:
    assert w.engine.status().status is status
    sends = len(w.broker.place_calls)
    w.clock.advance(timedelta(minutes=1))
    assert w.engine.run_session().status == "halted"
    assert len(w.broker.place_calls) == sends


def test_reconcile_runs_pre_trade_post_trade_and_end_of_day(tmp_path: Path) -> None:
    w = _traded(tmp_path)
    kinds = w.kinds()
    assert kinds.index("pre_trade") < kinds.index("send") < kinds.index("post_trade")
    w.broker.close_session(MON)
    w.clock.set(at(MON, 16, 30))
    assert w.engine.end_of_day() is Verdict.CLEAN
    # Read after the close with nothing open: the session's fills are final.
    assert w.kinds()[-2:] == ["end_of_day", "session_settled"]
    assert w.state.settled_sessions() == {MON}

    # Each of the three catches a break on its own and halts.
    pre = world(tmp_path / "pre")
    pre.broker.cash -= 1000
    report = pre.engine.run_session()
    assert report.status == "halted" and report.reason == "pre-trade reconcile: suspend"
    assert pre.broker.place_calls == [] and "plan" not in pre.kinds()

    post = world(tmp_path / "post")
    place = post.broker.place

    def place_and_lose_cash(order):  # type: ignore[no-untyped-def]
        post.broker.cash -= 1000  # an unexplained debit while orders go out
        return place(order)

    post.broker.place = place_and_lose_cash  # type: ignore[method-assign]
    report = post.engine.run_session()
    assert report.guard == ["pre-trade clean", "post-trade suspend"]
    assert post.engine.status().status is EngineStatus.SUSPENDED

    eod = _traded(tmp_path / "eod")
    eod.broker.close_session(MON)
    eod.clock.set(at(MON, 16, 30))
    eod.broker.cash -= 1000
    assert eod.engine.end_of_day() is Verdict.SUSPEND
    assert eod.engine.status().status is EngineStatus.SUSPENDED


def _cash(tmp_path: Path) -> World:
    w = _traded(tmp_path)
    w.broker.cash -= 1000
    return w


def _position(tmp_path: Path) -> World:
    w = _traded(tmp_path)
    w.broker.positions["AAA"] += 1
    return w


def _order_differs_from_claim(tmp_path: Path) -> World:
    w = _traded(tmp_path)
    w.broker.orders[0].qty += 1
    return w


def _fill_went_backwards(tmp_path: Path) -> World:
    w = _traded(tmp_path)
    order = w.broker.orders[0]
    order.filled -= 1
    w.broker.positions[order.symbol] -= 1
    return w


def _claim_never_reached_the_broker(tmp_path: Path) -> World:
    w = world(tmp_path)
    w.broker.refuse(symbol="AAA")
    place = w.broker.place

    def refused_but_unclear(order):  # type: ignore[no-untyped-def]
        place(order)
        raise ConnectionError("reset by peer")

    w.broker.place = refused_but_unclear  # type: ignore[method-assign]
    w.engine.run_session()
    w.clock.advance(timedelta(minutes=9))  # +1 below: the 10-minute grace has passed
    return w


def _working_after_its_session_closed(tmp_path: Path) -> World:
    w = world(tmp_path)
    w.broker.hold("AAA")
    w.engine.run_session()
    w.clock.set(at(MON, 16, 29))  # +1 below: after the close; the broker never expired it
    return w


@pytest.mark.parametrize(
    ("make_break", "expected"),
    [
        (_cash, BreakType.CASH_MISMATCH),
        (_position, BreakType.POSITION_MISMATCH),
        (_order_differs_from_claim, BreakType.ORDER_ORPHAN),
        (_fill_went_backwards, BreakType.ORDER_ORPHAN),
        (_claim_never_reached_the_broker, BreakType.FILL_MISSING),
        (_working_after_its_session_closed, BreakType.ORDER_ORPHAN),
    ],
    ids=lambda value: getattr(value, "__name__", "").strip("_") or None,
)
def test_any_break_suspends(
    tmp_path: Path, make_break: Callable[[Path], World], expected: BreakType
) -> None:
    w = make_break(tmp_path)
    w.clock.advance(timedelta(minutes=1))
    assert w.engine.reconcile() is Verdict.SUSPEND
    last = [e for e in w.state.events() if e.kind == "reconcile"][-1]
    assert last.detail["verdict"] == "suspend"
    assert expected.value in str(last.detail["detail"])
    assert w.engine.status().status is EngineStatus.SUSPENDED
    # No new orders until a human resumes, today or on the next session.
    sends = len(w.broker.place_calls)
    for when in (w.clock() + timedelta(minutes=1), at(TUE)):
        w.clock.set(when)
        report = w.engine.run_session()
        assert report.status in ("halted", "skipped"), report.summary()
    assert report.status == "halted"
    assert len(w.broker.place_calls) == sends


def test_unclaimed_broker_order_kills(tmp_path: Path) -> None:
    for tag in ("", "another-bot-7", "intent_ffffffffffffffffffffffff"):
        w = world(tmp_path / (tag or "untagged"))
        w.broker.rogue_order("AAA", 10, client_tag=tag)
        report = w.engine.run_session()
        assert report.status == "halted" and report.reason == "pre-trade reconcile: kill"
        assert w.broker.place_calls == []
        _halted_with_no_new_orders(w, EngineStatus.KILLED)

    # Mid-session too, and a later, lesser break never downgrades the kill.
    w = _traded(tmp_path / "later")
    w.broker.rogue_order("BBB", 3, Side.SELL)
    w.broker.cash -= 1000
    assert w.engine.reconcile() is Verdict.KILL
    w.broker.cash += 1000
    w.state.halt(EngineStatus.SUSPENDED, "a lesser automated halt")
    assert w.engine.status().status is EngineStatus.KILLED


def test_halt_persists_across_restart_and_only_human_clears(tmp_path: Path) -> None:
    w = _traded(tmp_path)
    w.broker.cash -= 1000
    assert w.engine.reconcile() is Verdict.SUSPEND

    # Fixing the cause does not clear the halt; neither does a clean reconcile or a restart.
    w.broker.cash += 1000
    w.clock.advance(timedelta(minutes=5))
    engine = w.restart()
    assert engine.status().status is EngineStatus.SUSPENDED
    assert engine.reconcile() is Verdict.CLEAN
    assert engine.status().status is EngineStatus.SUSPENDED
    assert engine.run_session().status == "halted"

    # Automation cannot clear it, through the API or the database.
    state = EngineState(w.folder / "state.sqlite", clock=w.clock)
    with pytest.raises(ValueError):
        state.halt(EngineStatus.ACTIVE, "automation trying to resume")
    with pytest.raises(ValueError):
        state.halt(EngineStatus.SUSPENDED, "pretending", actor="human:mallory")
    with pytest.raises(ValueError):
        engine.resume(by=" ", reason="no name given")
    with pytest.raises(ValueError):
        engine.resume(by="owner", reason="")
    for statement in (
        "UPDATE halt SET status = 'ACTIVE', actor = 'engine'",
        "DELETE FROM halt",
        "INSERT OR REPLACE INTO halt VALUES (1, 'ACTIVE', '', '2026-12-07', 'engine')",
    ):
        with closing(sqlite3.connect(w.folder / "state.sqlite")) as db:
            with pytest.raises(sqlite3.DatabaseError):
                db.execute(statement)
    assert EngineState(w.folder / "state.sqlite").halt_state().status is EngineStatus.SUSPENDED

    # A named human, with a reason, resumes; that survives a restart too.
    engine.resume(by="owner", reason="cash checked against the broker statement")
    halt = w.restart().status()
    assert halt.status is EngineStatus.ACTIVE and halt.actor == "human:owner"
    assert [e.detail["by"] for e in w.state.events() if e.kind == "resume"] == ["owner"]

    # KILLED is never downgraded by automation, even in the database.
    w.broker.rogue_order("CCC", 1)
    assert w.engine.reconcile() is Verdict.KILL
    w.engine.state.halt(EngineStatus.SUSPENDED, "automation")
    with closing(sqlite3.connect(w.folder / "state.sqlite")) as db:
        with pytest.raises(sqlite3.DatabaseError):
            db.execute("UPDATE halt SET status = 'SUSPENDED'")
    assert w.restart().status().status is EngineStatus.KILLED


# ------------------------------------------------------------------------- cash rules


def _ledger(cash: str, *, fills: tuple[recon.Fill, ...] = (), claims=()) -> LedgerState:  # type: ignore[no-untyped-def]
    return LedgerState(
        account_id="acct",
        baseline_positions=(),
        baseline_cash=Decimal(cash),
        baseline_at=datetime(2026, 12, 7, 14, 0, tzinfo=UTC),
        claims=claims,
        fills=fills,
    )


def _snapshot(cash: str, *, positions=(), orders=(), at_=None) -> BrokerSnapshot:  # type: ignore[no-untyped-def]
    return BrokerSnapshot(
        account_id="acct",
        session=MON,
        observed_at=at_ or at(MON, 11),
        cash=Decimal(cash),
        positions=positions,
        orders=orders,
    )


def test_cash_tolerance_is_never_widened(tmp_path: Path) -> None:
    # Cent rounding is the whole tolerance, and it is fixed.
    assert (CENT_ROUNDING_BASE, CENT_ROUNDING_PER_FILL) == (Decimal("0.02"), Decimal("0.005"))
    assert cash_rounding_allowance(0) == Decimal("0.02")
    assert cash_rounding_allowance(10) == Decimal("0.07")
    now = at(MON, 11)
    assert reconcile(_ledger("10000"), _snapshot("9999.98"), now, calendar=CAL).clean
    broken = reconcile(_ledger("10000"), _snapshot("9999.97"), now, calendar=CAL)
    assert [b.type for b in broken.breaks] == [BreakType.CASH_MISMATCH]
    assert not reconcile(_ledger("10000"), _snapshot("10000.03"), now, calendar=CAL).clean

    # No argument, field or setting anywhere can widen it.
    with pytest.raises(TypeError):
        ReconGuard(CAL, cash_tolerance=Decimal("100"))  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        reconcile(_ledger("1"), _snapshot("1"), now, calendar=CAL, cash_tolerance=1)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        RiskLimits(cash_tolerance=100.0)  # type: ignore[call-arg]
    for kind in (ReconGuard, RiskLimits, LedgerState):
        assert not [f.name for f in dataclasses.fields(kind) if "toler" in f.name]
    for fn in (reconcile, recon.infer_fee, recon.infer_financing, Engine.__init__):
        assert not [p for p in inspect.signature(fn).parameters if "toler" in p]
    assert not [
        p for p in inspect.signature(cash_rounding_allowance).parameters if p != "fill_count"
    ]

    # Through the engine: once today's financing is recorded, a further three-cent drift
    # the same day is a break, not something absorbed.
    w = world(tmp_path, Targets({"AAA": -0.04}), financing="0.05")
    w.engine.run_session()
    w.broker.close_session(MON)
    w.clock.set(at(MON, 16, 30))
    assert w.engine.end_of_day() is Verdict.CLEAN
    w.broker.advance_day(1)
    w.clock.set(at(TUE, 9, 0))
    assert w.engine.reconcile() is Verdict.CLEAN  # financing recorded
    w.broker.cash -= Decimal("0.03")
    w.clock.advance(timedelta(minutes=1))
    assert w.engine.reconcile() is Verdict.SUSPEND


def _one_fill(notional_price: str, cash: str) -> tuple[LedgerState, BrokerSnapshot]:
    """Ledger: 10,000 cash and a claim for 10 AAA. Broker: it filled at the price given."""

    claim = ClaimRecord(
        "intent-fee", MON, "acct", "AAA", Side.BUY, 10, Decimal(notional_price), at(MON, 10)
    )
    order = BrokerOrder(
        "B-1",
        "intent-fee",
        "AAA",
        Side.BUY,
        Decimal(10),
        Decimal(10),
        Decimal(notional_price),
        "filled",
        OrderState.FILLED,
    )
    return (
        _ledger("10000", claims=(claim,)),
        _snapshot(cash, positions=(Position("AAA", 10, notional_price),), orders=(order,)),
    )


def test_fees_inferred_only_within_cap(tmp_path: Path) -> None:
    # Cap per newly filled order: max(FEE_FLOOR, FEE_RATE x notional).
    assert fee_cap(Decimal("200")) == FEE_FLOOR == Decimal("5")
    assert fee_cap(Decimal("2000")) == FEE_RATE * 2000 == Decimal("10")
    guard = ReconGuard(CAL)
    now = at(MON, 11)
    ledger, at_cap = _one_fill("200", "7990.00")  # 2,000 bought, a 10.00 fee
    result = guard.check(ledger, at_cap, now)
    assert result.verdict is Verdict.CLEAN
    assert [(a.kind, a.amount) for a in result.adjustments] == [
        ("fee", Decimal("10.00")),
        ("rounding", Decimal("0")),
    ]
    _, over = _one_fill("200", "7989.98")  # 10.02 is above the cap
    assert infer_fee(ledger, over, guard.reconcile(ledger, over, now)) is None
    assert guard.check(ledger, over, now).verdict is Verdict.SUSPEND
    # A cash surplus is never a fee.
    _, credit = _one_fill("200", "8003.00")
    assert guard.check(ledger, credit, now).verdict is Verdict.SUSPEND

    # Through the engine: a 0.99 per-order fee is recorded; a 25.00 fee on ~4,000 orders
    # (cap 20.00 each) suspends and records nothing.
    ok = _traded(tmp_path / "ok", fee="0.99")
    fees = [e for e in ok.state.events() if e.kind == "cash_adjustment"]
    assert [e.detail["kind"] for e in fees] == ["fee"]
    assert Decimal(str(fees[0].detail["amount"])) == Decimal("2.97")

    big = world(tmp_path / "big", fee="25")
    report = big.engine.run_session()
    assert report.guard[-1] == "post-trade suspend"
    assert "cash_adjustment" not in big.kinds()
    # Once their fees are recorded, a later cash drop with no new fill is not a fee.
    later = _traded(tmp_path / "later", fee="0.99")
    later.broker.cash -= Decimal("3")
    later.clock.advance(timedelta(minutes=1))
    assert later.engine.reconcile() is Verdict.SUSPEND
    assert later.kinds().count("cash_adjustment") == 1


def _short_world(tmp_path: Path, rate: str) -> World:
    """80 AAA short at 50 (4,000 short notional), clean at Monday's close, then one night
    of financing at ``rate`` a year."""

    w = _traded(tmp_path, strategy=Targets({"AAA": -0.04}), financing=rate)
    assert w.broker.positions["AAA"] == -80
    w.broker.close_session(MON)
    w.clock.set(at(MON, 16, 30))
    assert w.engine.end_of_day() is Verdict.CLEAN
    w.broker.advance_day(1)
    w.clock.set(at(TUE, 9, 0))
    return w


def test_financing_inferred_only_within_cap(tmp_path: Path) -> None:
    cap = financing_cap(Decimal("4000"), 1)
    assert cap == Decimal("0.50") + Decimal("4000") * Decimal("0.10") / 365  # about 1.60

    within = _short_world(tmp_path / "within", "0.05")  # 0.55 charged
    assert within.broker.financing_charged == Decimal("0.55")
    assert within.engine.reconcile("pre_trade") is Verdict.CLEAN
    (item,) = [e for e in within.state.events() if e.kind == "cash_adjustment"][-1:]
    assert item.detail["kind"] == "financing" and item.detail["key"] == "financing:2026-12-08"
    assert Decimal(str(item.detail["amount"])) == Decimal("0.55")
    # Re-observing the same amount is a no-op; a different amount the same day breaks.
    within.clock.advance(timedelta(minutes=30))
    assert within.engine.reconcile() is Verdict.CLEAN
    assert within.kinds().count("cash_adjustment") == 1  # still only the one
    within.broker.cash -= Decimal("0.40")
    within.clock.advance(timedelta(minutes=1))
    assert within.engine.reconcile() is Verdict.SUSPEND

    over = _short_world(tmp_path / "over", "0.40")  # 4.38 charged, cap about 1.60
    assert over.broker.financing_charged == Decimal("4.38")
    assert over.engine.run_session().status == "halted"
    assert over.engine.status().status is EngineStatus.SUSPENDED
    assert not [e for e in over.state.events() if e.detail.get("kind") == "financing"]


def test_claims_are_scoped_to_their_own_session(tmp_path: Path) -> None:
    # Monday: the AAA order never reaches the broker and the reply is lost.
    w = world(tmp_path)
    w.broker.refuse(symbol="AAA")
    place = w.broker.place

    def refused_but_unclear(order):  # type: ignore[no-untyped-def]
        place(order)
        raise TimeoutError("no reply")

    w.broker.place = refused_but_unclear  # type: ignore[method-assign]
    w.engine.run_session()
    (lost,) = [c for c in w.claims.claims(MON) if c.symbol == "AAA"]
    w.broker.place = place  # type: ignore[method-assign]
    w.broker.close_session(MON)
    w.clock.set(at(MON, 16, 30))
    assert w.engine.end_of_day() is Verdict.CLEAN  # Monday has closed: it can never fill

    # Tuesday morning, before Tuesday's close: Monday's claim stays in Monday. It is not
    # a missing fill and does not block Tuesday's orders.
    w.clock.set(at(TUE, 7, 33))
    assert w.engine.reconcile("pre_trade") is Verdict.CLEAN
    assert lost.session == MON and w.claims.claims(TUE) == []
    w.clock.set(at(TUE, 9, 45))
    report = w.engine.run_session()
    assert report.status == "traded", report.summary()
    assert {c.symbol for c in w.claims.claims(TUE)} == {"AAA"}

    # A claim of today's still-open session still breaks after the grace.
    w.broker.refuse(symbol="BBB")
    w.broker.set_prices({"BBB": 60})  # BBB now needs topping up

    def unclear(order):  # type: ignore[no-untyped-def]
        place(order)
        raise TimeoutError("no reply")

    w.broker.place = unclear  # type: ignore[method-assign]
    w.clock.advance(timedelta(minutes=1))
    w.engine.run_session()
    assert any(c.symbol == "BBB" for c in w.claims.claims(TUE))
    w.clock.advance(timedelta(minutes=11))
    assert w.engine.reconcile() is Verdict.SUSPEND


def test_unknown_status_classified_from_fill_quantities(tmp_path: Path) -> None:
    known = {"working": OrderState.WORKING, "filled": OrderState.FILLED}
    assert classify_status("status_3", 3, 3, known) is OrderState.FILLED
    assert classify_status("status_9", 3, 2, known) is OrderState.PARTIAL
    assert classify_status("status_6", 3, 0, known) is OrderState.UNKNOWN_UNFILLED
    # A known "filled" whose fills disagree is reclassified from the fills.
    assert classify_status("FILLED", 3, 1, known) is OrderState.PARTIAL
    assert classify_status(" Working ", 3, 0, known) is OrderState.WORKING

    class Hostile:
        def __str__(self) -> str:
            raise RuntimeError("no")

    for raw, qty, filled in ((None, 3, 0), (Hostile(), 3, 0), (6, "x", None), ("", 0, 0)):
        assert classify_status(raw, qty, filled, known) is OrderState.UNKNOWN_UNFILLED

    # Through the engine: a filled order reporting an unknown status still counts as
    # filled; an unfilled one blocks new orders and is never assumed cancelled, so
    # still reported that way after the close it is a break.
    w = world(tmp_path)
    w.broker.unknown_status("BBB", "status_code_3")
    w.broker.hold("CCC")
    w.broker.unknown_status("CCC", "status_code_6")
    report = w.engine.run_session()
    assert report.guard == ["pre-trade clean", "post-trade clean"]
    states = {o.symbol: o.state for o in w.broker.snapshot(MON).orders}
    assert states == {
        "AAA": OrderState.FILLED,
        "BBB": OrderState.FILLED,
        "CCC": OrderState.UNKNOWN_UNFILLED,
    }
    w.clock.advance(timedelta(minutes=1))
    blocked = w.engine.run_session()
    assert blocked.status == "no_orders" and "still open" in blocked.reason
    w.broker.close_session(MON)
    w.clock.set(at(MON, 16, 30))
    assert w.engine.end_of_day() is Verdict.SUSPEND
    assert w.engine.status().status is EngineStatus.SUSPENDED


def test_cash_tolerance_does_not_grow_with_fill_history(tmp_path: Path) -> None:
    """The per-fill cent allowance covers only fills no CLEAN reconciliation has checked.
    1,000 historical fills never again forgive a 5.00 loss."""

    claims = tuple(
        ClaimRecord(f"intent-{n}", MON, "acct", "AAA", Side.BUY, 1, Decimal(50), at(MON, 10))
        for n in range(1000)
    )
    fills = tuple(
        recon.Fill(f"B-{n}", f"intent-{n}", Decimal(1), Decimal(50), at(MON, 10))
        for n in range(1000)
    )
    ledger = _ledger("100000", fills=fills, claims=claims)
    later = at(TUE, 11)
    held = (Position("AAA", 1000, 50),)
    exact = dataclasses.replace(_snapshot("50000", positions=held, at_=later), session=TUE)
    guard = ReconGuard(CAL)
    first = guard.check(ledger, exact, later)
    assert first.verdict is Verdict.CLEAN
    (checkpoint,) = first.adjustments
    assert checkpoint.kind == "rounding" and checkpoint.amount == 0
    assert len(checkpoint.detail["covers"]) == 1000  # type: ignore[arg-type]
    checked = ledger.with_adjustment(checkpoint)
    # From now on the allowance is the base two cents: those fills are checked for good.
    assert guard.reconcile(checked, exact, later).allowance == CENT_ROUNDING_BASE
    five_short = dataclasses.replace(exact, cash=Decimal("49995"))
    result = guard.check(checked, five_short, later)
    assert result.verdict is Verdict.SUSPEND and result.adjustments == ()
    assert [b.type for b in result.reconciliation.breaks] == [BreakType.CASH_MISMATCH]
    three_cents = dataclasses.replace(exact, cash=Decimal("49999.97"))
    assert guard.reconcile(checked, three_cents, later).breaks  # past two cents: a break

    # Through the engine: after each clean reconcile, the fills it saw are checked, so
    # the allowance does not creep up day after day.
    w = world(tmp_path)
    for day in (MON, TUE):
        w.clock.set(at(day))
        w.broker.set_prices({"AAA": 50 if day == MON else 52})
        assert w.engine.run_session().guard[0] == "pre-trade clean"
        w.broker.close_session(day)
        w.clock.set(at(day, 16, 30))
        assert w.engine.end_of_day() is Verdict.CLEAN
    snapshot = w.broker.snapshot(TUE)
    again = w.engine.guard.reconcile(w.state.ledger(w.claims), snapshot, w.clock())
    assert again.fill_count >= 3 and again.unchecked_fills == ()
    assert again.allowance == CENT_ROUNDING_BASE
    assert "rounding_checkpoint" in w.kinds()


@pytest.mark.parametrize("left_open", ["working", "partial", "unknown_unfilled"])
def test_order_still_open_after_its_session_closed_suspends(tmp_path: Path, left_open: str) -> None:
    """WORKING, PARTIAL and UNKNOWN_UNFILLED all may still trade. Left open after the
    close, each is a break at end of day and on later days, and no duplicate is sent."""

    w = world(tmp_path)
    w.broker.hold("AAA")
    if left_open == "unknown_unfilled":
        w.broker.unknown_status("AAA", "pending_whatever")
    assert w.engine.run_session().guard == ["pre-trade clean", "post-trade clean"]
    (resting,) = [o for o in w.broker.orders if o.symbol == "AAA"]
    if left_open == "partial":
        w.broker.fill(resting.order_id, 40)
    state = w.broker.snapshot(MON).orders[0].state
    assert state.value == left_open
    w.clock.set(at(MON, 16, 30))  # closed; the broker never expired the order
    assert w.engine.end_of_day() is Verdict.SUSPEND
    assert f"still open ({left_open}) after its session closed" in w.engine.status().reason

    # A human resumes without fixing it: the next session still sees the order (it is
    # open, whatever day it was created) and suspends again instead of buying more.
    w.engine.resume(by="operator", reason="resumed too early")
    w.clock.set(at(TUE))
    report = w.engine.run_session()
    assert report.status == "halted" and report.reason == "pre-trade reconcile: suspend"
    assert [o.symbol for o in w.broker.orders].count("AAA") == 1


def test_unclaimed_order_resting_from_an_earlier_session_kills(tmp_path: Path) -> None:
    w = _traded(tmp_path)
    w.broker.close_session(MON)
    w.clock.set(at(MON, 16, 30))
    assert w.engine.end_of_day() is Verdict.CLEAN
    w.clock.set(at(MON, 20))  # after the end-of-day reconcile, someone enters an order
    rogue = w.broker.rogue_order("DDD", 500)
    sends = len(w.broker.place_calls)
    w.clock.set(at(TUE))
    report = w.engine.run_session()
    assert report.status == "halted" and report.reason == "pre-trade reconcile: kill"
    assert rogue in w.engine.status().reason
    assert w.engine.status().status is EngineStatus.KILLED
    assert len(w.broker.place_calls) == sends


def _fill_after_post_trade(tmp_path: Path) -> World:
    """Monday's AAA order rests through the post-trade reconcile and fills at 15:00."""

    w = world(tmp_path)
    w.broker.hold("AAA")
    assert w.engine.run_session().guard == ["pre-trade clean", "post-trade clean"]
    (resting,) = [o for o in w.broker.orders if o.symbol == "AAA"]
    w.clock.set(at(MON, 15))
    w.broker.fill(resting.order_id)
    w.broker.close_session(MON)
    return w


def test_fill_missed_in_its_own_session_is_caught_up(tmp_path: Path) -> None:
    # End of day runs after midnight, on Tuesday's date: it still reads Monday's orders.
    late = _fill_after_post_trade(tmp_path / "late")
    late.clock.set(at(TUE, 0, 15))
    assert late.engine.end_of_day() is Verdict.CLEAN
    assert late.engine.status().status is EngineStatus.ACTIVE
    assert late.state.settled_sessions() == {MON}
    assert {f.intent_id for f in late.state.ledger(late.claims).fills} == {
        c.intent_id for c in late.claims.claims(MON)
    }
    late.clock.set(at(TUE))
    report = late.engine.run_session()
    assert report.guard[0] == "pre-trade clean", report.summary()
    assert "catch_up" not in late.kinds()[late.kinds().index("end_of_day") + 1 :]

    # No end-of-day reconcile at all: Tuesday's pre-trade reconcile catches up first.
    skipped = _fill_after_post_trade(tmp_path / "skipped")
    skipped.clock.set(at(TUE))
    report = skipped.engine.run_session()
    assert report.guard[0] == "pre-trade clean", report.summary()
    catch_up = [e for e in skipped.state.events() if e.kind == "catch_up"]
    assert [(e.detail["session"], e.detail["new_fills"]) for e in catch_up] == [
        (MON.isoformat(), 1)
    ]
    # Preflight and dry runs see the same, without writing anything.
    dry = _fill_after_post_trade(tmp_path / "dry")
    dry.clock.set(at(TUE))
    events = len(dry.state.events())
    preflight = dry.engine.preflight()
    assert preflight.ok, preflight.summary()
    assert "would store 1 fill(s) from earlier sessions" in preflight.summary()
    assert dry.engine.run_session(dry_run=True).status == "dry_run"
    assert len(dry.state.events()) == events and dry.state.settled_sessions() == frozenset()

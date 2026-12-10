"""Replay of incident 2026-11-27 (Fri): the pre-trade guard broke on the final session.

At 07:33:59 ET the guard found five breaks (ledger event 387) and suspended the
strategy, so the last competition session placed no orders:

* four ``fill_missing`` breaks for the 11-24 REIT shorts BXP, CPT, ESS and FRT, which the
  broker had refused before any order existed. The "after the close" rule looked at
  the reconciling run's session (11-27, not yet closed) instead of each claim's own
  session (11-24, closed three days earlier);
* one ``cash_mismatch``: the ledger projected 85,084.523, the broker reported 85,078.704.
  5.819 of short financing on 29,612.72 short over two days (11-25 EOD to 11-27),
  charged straight to cash with no order.

The fixes, replayed with the incident's numbers (from Foundry's
``tests/broker/test_financing.py`` and the incident report): claims stay in their own
session for good, and financing is inferred once per date within
``0.50 + short notional x 10%/yr x days`` (about 16.73 here). Anything above the cap,
or a second, different amount the same date, stays a break.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from foundry_exec.core.calendar import ET, us_equities
from foundry_exec.core.claims import ClaimRecord
from foundry_exec.core.recon import (
    FINANCING_FLOOR,
    BreakType,
    LedgerConflictError,
    LedgerState,
    ReconGuard,
    Verdict,
    financing_cap,
    infer_financing,
    reconcile,
    short_notional,
)
from foundry_exec.core.simulated import SimulatedBroker
from foundry_exec.core.store import EngineStatus
from foundry_exec.core.strategy import StrategyContext
from foundry_exec.core.types import (
    BrokerSnapshot,
    Position,
    PricedOrder,
    Side,
    SubmitResult,
    SubmitStatus,
)
from tests.invariants.helpers import Targets, World, at, world

TUE, WED, THU, FRI = (date(2026, 11, day) for day in (24, 25, 26, 27))
#: Thanksgiving closed the market on 11-26; 11-27 closed early at 13:00 ET.
CAL = us_equities(holidays=[THU], early_closes={FRI: time(13, 0)})
#: The clean 11-25 EOD, the 07:33:59 guard, and the 12:30 early-close EOD.
ANCHOR = datetime(2026, 11, 25, 16, 20, tzinfo=ET)
GUARD = datetime(2026, 11, 27, 7, 33, 59, tzinfo=ET)
EOD = datetime(2026, 11, 27, 12, 30, tzinfo=ET)
LEDGER_CASH = Decimal("85084.523")
BROKER_CASH = Decimal("85078.704")
FINANCING = Decimal("5.819")
#: 93 short at 318.416344 is the 29,612.72 of short notional the broker reported.
SHORT = Position("ZBRA", -93, "318.416344")
LONG = Position("TJX", 8, "146.4")
#: The four refused 11-24 REIT shorts, with their claim ids from ledger event 387.
REITS = {
    "BXP": "intent_fc3923715c73700c184e9ef2",
    "CPT": "intent_684a4e628cf01cc944223668",
    "ESS": "intent_04e3d922b1623b20b3ac3d55",
    "FRT": "intent_d9ddfaebbe447073faf3f923",
}
REIT_PRICES = {
    "BXP": Decimal("72.10"),
    "CPT": Decimal("110.35"),
    "ESS": Decimal("270.80"),
    "FRT": Decimal("98.60"),
}
SHORT_NOTIONAL = abs(SHORT.quantity) * SHORT.price
#: The financing cap at the guard: two calendar days since the 11-25 EOD.
GUARD_CAP = financing_cap(SHORT_NOTIONAL, 2)
#: The simulated account: MSFT makes the long book 44,793.603, the figure in the 09:30
#: cash payload; the REITs are what the 11-24 planner wanted to short.
WEEK_PRICES: dict[str, object] = {
    "ZBRA": SHORT.price,
    "TJX": LONG.price,
    "MSFT": Decimal("436.22403"),
    **REIT_PRICES,
}
WEEK_HELD: dict[str, object] = {"ZBRA": -93, "TJX": 8, "MSFT": 100}


def _reit_claims(session: date = TUE, claimed_on: date | None = None) -> tuple[ClaimRecord, ...]:
    claimed_at = datetime.combine(claimed_on or session, time(9, 35), ET)
    return tuple(
        ClaimRecord(
            intent_id=iid,
            session=session,
            account_id="paper-001",
            symbol=symbol,
            side=Side.SELL,
            quantity=int(2000 / REIT_PRICES[symbol]),
            limit_price=REIT_PRICES[symbol],
            claimed_at=claimed_at,
        )
        for symbol, iid in REITS.items()
    )


def _ledger(**kw: object) -> LedgerState:
    """The ledger as of the clean 11-25 EOD: the four refused claims, no fill for them."""

    fields: dict[str, object] = {
        "account_id": "paper-001",
        "baseline_positions": (SHORT, LONG),
        "baseline_cash": LEDGER_CASH,
        "baseline_at": ANCHOR,
        "claims": _reit_claims(),
    }
    fields.update(kw)
    return LedgerState(**fields)  # type: ignore[arg-type]


def _broker(
    cash: Decimal, *, now: datetime = GUARD, short: Position = SHORT, session: date = FRI
) -> BrokerSnapshot:
    return BrokerSnapshot("paper-001", session, now, cash, (short, LONG), ())


# ------------------------------------------------------- 24-27 November, simulated


def _week_strategy(ctx: StrategyContext) -> dict[str, float]:
    """Hold the book; on 11-24 add the four REIT shorts, on 11-25 buy 4 TJX."""

    def hold(symbol: str, shares: float) -> float:
        # Half a share of headroom, so truncation lands exactly on ``shares``.
        pad = 0.5 if shares >= 0 else -0.5
        return (shares + pad) * ctx.prices[symbol] / ctx.book_value

    targets = {s: hold(s, q) for s, q in ctx.positions.items()}
    if ctx.session == TUE:  # the planner adds four REIT shorts of 2% each
        targets |= dict.fromkeys(REITS, -0.02)
    if ctx.session == WED:  # an ordinary day
        targets["TJX"] = hold("TJX", 12)
    return targets


def _replay_to_friday(tmp_path: Path, charge: Decimal) -> World:
    """Run 11-24 to the night before 11-27 and have the broker book ``charge`` to cash
    with no order (financing over Thanksgiving). Returns the world at 06:00 on 11-27."""

    def setup(broker: SimulatedBroker) -> None:
        # Start cash such that after Wednesday's TJX buy the ledger projects 85,084.523.
        broker.cash = LEDGER_CASH + 4 * broker.quotes(["TJX"])["TJX"].ask
        for symbol in REITS:
            broker.refuse(symbol=symbol)

    w = world(
        tmp_path,
        Targets(_week_strategy, ("MSFT", "TJX", "ZBRA", *REITS)),
        prices=WEEK_PRICES,
        positions=WEEK_HELD,
        start=at(TUE, 9, 30),
        setup=setup,
        calendar=CAL,
    )
    place = w.broker.place

    def refusal_not_understood(order: PricedOrder) -> SubmitResult:
        # The broker refused the REIT shorts before creating an order, but the reply
        # was not one the adapter could classify: UNCERTAIN, the worst case for
        # reconciliation (a clear REJECTED_BY_BROKER would be quiet anyway).
        result = place(order)
        if result.status is SubmitStatus.REJECTED_BY_BROKER:
            return SubmitResult(SubmitStatus.UNCERTAIN, None, f"unrecognised: {result.message}")
        return result

    w.broker.place = refusal_not_understood  # type: ignore[method-assign]

    # Tuesday 11-24: the four REIT shorts are claimed, refused, recorded UNCERTAIN.
    w.clock.set(at(TUE, 9, 35))
    tuesday = w.engine.run_session()
    assert tuesday.status == "traded", tuesday.summary()
    assert {
        o.symbol: o.result.status for o in tuesday.outcomes.values() if o.result
    } == dict.fromkeys(REITS, SubmitStatus.UNCERTAIN)
    assert tuesday.guard == ["pre-trade clean", "post-trade clean"]  # within the grace
    assert w.broker.orders == []
    w.broker.close_session(TUE)
    w.clock.set(at(TUE, 16, 20))
    assert w.engine.end_of_day() is Verdict.CLEAN

    # Wednesday 11-25: an ordinary day (buy 4 TJX), and a clean EOD at 16:20.
    w.clock.set(at(WED, 9, 35))
    wednesday = w.engine.run_session()
    assert wednesday.status == "traded" and wednesday.guard[-1] == "post-trade clean"
    assert {c.symbol for c in w.claims.claims(WED)} == {"TJX"}
    w.broker.close_session(WED)
    w.clock.set(at(WED, 16, 20))
    assert w.engine.end_of_day() is Verdict.CLEAN
    assert w.state.ledger(w.claims).fills[-1].observed_at.astimezone(ET).date() == WED
    assert w.broker.cash == LEDGER_CASH  # broker and ledger agree: 85,084.523

    # Thursday 11-26: Thanksgiving. Overnight the broker books financing to cash.
    w.clock.set(at(THU, 7, 20))
    assert w.engine.run_session().reason == "not a trading day"
    w.broker.cash -= charge
    w.clock.set(at(FRI, 6, 0))
    return w


def _adjustments(w: World) -> list[tuple[str, str, Decimal]]:
    """Recorded cash adjustments, leaving out rounding checkpoints (which only mark
    fills as checked by a CLEAN reconciliation)."""

    return [
        (a.kind, a.key, a.amount)
        for a in w.state.ledger(w.claims).adjustments
        if a.kind != "rounding"
    ]


# ------------------------------------------------------------------------------ tests


def test_incident_2026_11_27_stale_session_claims_quiet_before_todays_close(
    tmp_path: Path,
) -> None:
    ledger = _ledger()
    guard = ReconGuard(CAL)

    # What the 07:33:59 guard saw: it keyed "after the close" on its own run's session
    # (11-27, still open), as if the 11-24 claims belonged to it. Ledger event 387's
    # five breaks come back exactly.
    as_if_today = _ledger(claims=_reit_claims(FRI, claimed_on=TUE))
    old = reconcile(as_if_today, _broker(BROKER_CASH), GUARD, calendar=CAL)
    assert sorted((b.type, b.symbol) for b in old.breaks) == [
        (BreakType.CASH_MISMATCH, None),
        *((BreakType.FILL_MISSING, s) for s in sorted(REITS)),
    ]
    assert (old.projected_cash, old.broker_cash) == (LEDGER_CASH, BROKER_CASH)

    # The fix: each claim's own session (11-24, closed) decides. At 07:33:59, before
    # today's close, the four claims are quiet; only the cash gap remains...
    recon = reconcile(ledger, _broker(BROKER_CASH), GUARD, calendar=CAL)
    assert [b.type for b in recon.breaks] == [BreakType.CASH_MISMATCH]
    # ... and the guard explains it as financing within the cap: CLEAN, no suspension.
    result = guard.check(ledger, _broker(BROKER_CASH), GUARD)
    assert result.verdict is Verdict.CLEAN, result.reconciliation.breaks
    (financing,) = result.adjustments
    assert (financing.kind, financing.key, financing.amount) == (
        "financing",
        "financing:2026-11-27",
        FINANCING,
    )
    # Still quiet at the 12:30 EOD, which ran before the 13:00 early close, with
    # ZBRA at its 12:30 mark (29,829.733 short).
    marked = Position("ZBRA", -93, Decimal("29829.733") / 93)
    eod = guard.check(
        ledger.with_adjustment(financing),
        _broker(BROKER_CASH, now=EOD, short=marked),
        EOD,
    )
    assert eod.verdict is Verdict.CLEAN and eod.adjustments == ()
    assert eod.reconciliation.projected_cash == BROKER_CASH  # 85,084.523 - 5.819
    # A claim of today's own, still-open session still breaks after the 10 minutes.
    today = _reit_claims(FRI)[:1]
    late = datetime.combine(FRI, time(9, 46), ET)
    same_day = reconcile(_ledger(claims=today), _broker(LEDGER_CASH, now=late), late, calendar=CAL)
    assert [(b.type, b.symbol) for b in same_day.breaks] == [(BreakType.FILL_MISSING, "BXP")]

    # The same week through the engine: claims written on 11-24, refused without an
    # order and recorded UNCERTAIN, never break a later session's checks.
    w = _replay_to_friday(tmp_path, FINANCING)
    # 06:30 preflight: reconciles read-only and would record the financing. It writes
    # nothing (in Foundry the preflight read only the last EOD report).
    w.clock.set(at(FRI, 6, 30))
    events = len(w.state.events())
    preflight = w.engine.preflight()
    assert preflight.ok, preflight.summary()
    recon_check = next(c for c in preflight.checks if c.name == "reconcile")
    assert recon_check.detail.endswith("would record financing 5.819")
    assert len(w.state.events()) == events and _adjustments(w) == []
    # 07:33:59 guard: clean, financing recorded, still ACTIVE. No order is resent.
    w.clock.set(GUARD)
    report = w.engine.run_session()
    assert report.guard == ["pre-trade clean"], report.summary()
    assert report.status == "no_orders" and report.reason == "nothing to trade"
    assert w.engine.status().status is EngineStatus.ACTIVE
    assert _adjustments(w) == [("financing", "financing:2026-11-27", FINANCING)]
    for symbol, iid in ((c.symbol, c.intent_id) for c in w.claims.claims(TUE)):
        assert symbol in REITS and w.broker.place_calls.count(iid) == 1
        assert w.claims.latest_status(iid) is SubmitStatus.UNCERTAIN  # left as it was
    # 12:30 early-close EOD, before the 13:00 close: clean, the same NAV basis.
    w.broker.set_prices({"ZBRA": Decimal("29829.733") / 93})
    w.clock.set(EOD)
    assert w.engine.end_of_day() is Verdict.CLEAN
    last = [e for e in w.state.events() if e.kind == "end_of_day"][-1]
    assert Decimal(str(last.detail["projected_cash"])) == BROKER_CASH
    assert len(_adjustments(w)) == 1


def test_incident_2026_11_27_financing_within_cap_is_recorded(tmp_path: Path) -> None:
    # The cap: 0.50 + 29,612.72 x 10%/yr x 2 days = about 16.73.
    assert abs(SHORT_NOTIONAL - Decimal("29612.72")) <= Decimal("0.01")
    assert GUARD_CAP == FINANCING_FLOOR + SHORT_NOTIONAL * Decimal("0.10") * 2 / 365
    assert GUARD_CAP.quantize(Decimal("0.01")) == Decimal("16.73")
    one_day = financing_cap(SHORT_NOTIONAL, 1)
    assert GUARD_CAP - FINANCING_FLOOR == 2 * (one_day - FINANCING_FLOOR)
    assert financing_cap(Decimal(0), 5) == FINANCING_FLOOR

    ledger, guard = _ledger(), ReconGuard(CAL)
    snapshot = _broker(BROKER_CASH)
    recon = guard.reconcile(ledger, snapshot, GUARD)
    item = infer_financing(ledger, snapshot, recon, GUARD, tz=ET)
    assert item is not None
    assert (item.kind, item.key, item.amount) == ("financing", "financing:2026-11-27", FINANCING)
    assert item.detail["days"] == 2
    assert Decimal(str(item.detail["short_notional"])) == SHORT_NOTIONAL
    assert short_notional(snapshot) == SHORT_NOTIONAL
    # Netting it makes the same observation clean; re-observing it is a no-op.
    adjusted = ledger.with_adjustment(item)
    assert guard.reconcile(adjusted, snapshot, GUARD).clean
    assert adjusted.with_adjustment(item) is adjusted
    assert guard.check(adjusted, snapshot, GUARD + timedelta(minutes=30)).adjustments == ()
    # A different amount for the same date is a conflict, never a second adjustment.
    with pytest.raises(LedgerConflictError):
        adjusted.with_adjustment(type(item)("financing", item.key, Decimal(7), GUARD))
    later = GUARD + timedelta(hours=5)
    drift = _broker(BROKER_CASH - 1, now=later)
    assert (
        infer_financing(adjusted, drift, guard.reconcile(adjusted, drift, later), later, tz=ET)
        is None
    )
    assert guard.check(adjusted, drift, later).verdict is Verdict.SUSPEND
    # Credits are accepted (a negative charge); cent rounding alone is no adjustment.
    credit = guard.check(ledger, _broker(LEDGER_CASH + 3), GUARD)
    assert credit.verdict is Verdict.CLEAN and credit.adjustments[0].amount == Decimal(-3)
    rounding = guard.check(ledger, _broker(LEDGER_CASH - Decimal("0.01")), GUARD)
    assert rounding.verdict is Verdict.CLEAN
    assert [a.kind for a in rounding.adjustments] in ([], ["rounding"])
    # Right up to the cap is explained.
    at_cap = LEDGER_CASH - GUARD_CAP.quantize(Decimal("0.001"), rounding="ROUND_DOWN")
    assert guard.check(ledger, _broker(at_cap), GUARD).verdict is Verdict.CLEAN

    # Through the engine, durably: recorded once at the guard, kept across a restart,
    # and the 12:30 EOD re-observation adds nothing.
    w = _replay_to_friday(tmp_path, FINANCING)
    w.clock.set(GUARD)
    assert w.engine.reconcile("pre_trade") is Verdict.CLEAN
    (event,) = [e for e in w.state.events() if e.kind == "cash_adjustment"]
    assert event.detail["kind"] == "financing" and event.detail["key"] == "financing:2026-11-27"
    assert Decimal(str(event.detail["amount"])) == FINANCING
    engine = w.restart()
    w.clock.set(EOD)
    assert engine.end_of_day() is Verdict.CLEAN
    assert _adjustments(w) == [("financing", "financing:2026-11-27", FINANCING)]
    with pytest.raises(LedgerConflictError):
        engine.state.record_adjustment(
            type(item)("financing", "financing:2026-11-27", Decimal("7.00"), EOD)
        )
    # A second, different drift the same day stays a break.
    w.broker.cash -= Decimal("1.00")
    w.clock.advance(timedelta(minutes=1))
    assert engine.reconcile() is Verdict.SUSPEND
    assert len(_adjustments(w)) == 1


def test_incident_2026_11_27_financing_over_cap_breaks(tmp_path: Path) -> None:
    ledger, guard = _ledger(), ReconGuard(CAL)
    # Just past the cap: a break, nothing inferred.
    over = _broker(LEDGER_CASH - GUARD_CAP - Decimal("0.001"))
    recon = guard.reconcile(ledger, over, GUARD)
    assert infer_financing(ledger, over, recon, GUARD, tz=ET) is None
    assert guard.check(ledger, over, GUARD).verdict is Verdict.SUSPEND
    # Foundry's "large unexplained drop": 100.00 suspends.
    assert guard.check(ledger, _broker(LEDGER_CASH - 100), GUARD).verdict is Verdict.SUSPEND
    # Without a short book only the 0.50 floor is explainable, so 5.82 breaks.
    flat = Position("ZBRA", 0, SHORT.price)
    no_short = LedgerState("paper-001", (flat, LONG), LEDGER_CASH, ANCHOR, claims=_reit_claims())
    assert (
        guard.check(no_short, _broker(LEDGER_CASH - Decimal("5.82"), short=flat), GUARD).verdict
        is Verdict.SUSPEND
    )
    # Any other break blocks the inference: a moved position plus the 5.819.
    moved = Position("ZBRA", -94, SHORT.price)
    blocked = guard.check(ledger, _broker(BROKER_CASH, short=moved), GUARD)
    assert blocked.verdict is Verdict.SUSPEND and blocked.adjustments == ()
    assert {b.type for b in blocked.reconciliation.breaks} == {
        BreakType.CASH_MISMATCH,
        BreakType.POSITION_MISMATCH,
    }

    # Through the engine: a 100.00 overnight drop suspends at the guard, records
    # nothing, keeps breaking at the EOD, and only a human clears it.
    w = _replay_to_friday(tmp_path, Decimal("100.00"))
    w.clock.set(GUARD)
    report = w.engine.run_session()
    assert report.status == "halted" and report.reason == "pre-trade reconcile: suspend"
    assert w.engine.status().status is EngineStatus.SUSPENDED
    assert _adjustments(w) == [] and "plan" not in w.kinds()[-3:]
    w.clock.set(EOD)
    assert w.engine.end_of_day() is Verdict.SUSPEND
    # A human books the correction; the halt still stands until they resume.
    w.engine.record_cash_correction(Decimal("100.00"), by="owner", reason="broker statement")
    w.clock.advance(timedelta(minutes=1))
    assert w.engine.reconcile() is Verdict.CLEAN
    assert w.engine.status().status is EngineStatus.SUSPENDED
    w.engine.resume(by="owner", reason="cash agreed with the broker statement")
    assert w.engine.status().status is EngineStatus.ACTIVE

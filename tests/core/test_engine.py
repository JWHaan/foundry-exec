"""The engine end to end against the simulated broker (ported from PR #1, extended)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from foundry_exec.core.data import InMemoryMarketData
from foundry_exec.core.engine import CancelRefusedError, Engine, open_state_folder
from foundry_exec.core.recon import Verdict
from foundry_exec.core.review import (
    AuditAction,
    AuditContext,
    AuditDecision,
    JudgeContext,
    JudgeDecision,
    OrderVerdict,
)
from foundry_exec.core.simulated import SimulatedBroker
from foundry_exec.core.store import EngineStatus, StateError
from foundry_exec.core.types import SubmitStatus
from tests.core.helpers import MON, PRICES, Fixed, at, make


def kinds(engine: Engine) -> list[str]:
    return [e.kind for e in engine.state.events()]


def test_happy_path_trades_and_reconciles_clean(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    report = engine.run_session()
    assert report.status == "traded", report.summary()
    assert report.guard == ["pre-trade clean", "post-trade clean"]
    assert broker.positions == {"AAA": 80, "BBB": 33, "CCC": 37}
    assert engine.status().status is EngineStatus.ACTIVE
    assert "cash_adjustment" in kinds(engine)  # fees explained
    assert {"pre_trade", "plan", "send", "post_trade"} <= set(kinds(engine))
    assert all(r.startswith("submitted") for r in report.results.values())


def test_rerunning_a_session_never_sends_an_intent_twice(tmp_path: Path) -> None:
    engine, broker, clock = make(tmp_path)
    engine.run_session()
    clock.advance(timedelta(minutes=5))
    assert engine.run_session().status == "no_orders"
    assert max(broker.sends_per_intent().values()) == 1 and len(broker.orders) == 3


def test_lost_reply_is_uncertain_never_resent_and_reconciled(tmp_path: Path) -> None:
    engine, broker, clock = make(tmp_path)
    broker.lose_reply_on(nth=1, raise_timeout=True)
    report = engine.run_session()
    assert sum(r.startswith("uncertain") for r in report.results.values()) == 1
    assert report.guard[-1] == "post-trade clean"  # found by its intent id
    clock.advance(timedelta(minutes=5))
    engine.run_session()
    assert max(broker.sends_per_intent().values()) == 1


def test_lost_reply_with_no_order_suspends_after_grace(tmp_path: Path) -> None:
    engine, broker, clock = make(tmp_path)
    broker.refuse(symbol="AAA")  # refused before any order exists ...
    original = broker.place

    def place_then_lie(order):  # type: ignore[no-untyped-def]
        original(order)
        raise TimeoutError("no reply")  # ... but the engine only sees a timeout

    broker.place = place_then_lie  # type: ignore[method-assign]
    engine.run_session()
    # Within the grace period, nothing new is sent while that outcome is unknown, even
    # if prices move enough to re-size the order under a different intent id.
    broker.set_prices({"AAA": 51})
    clock.advance(timedelta(minutes=2))
    report = engine.run_session()
    assert report.status == "no_orders" and "uncertain" in report.reason
    assert broker.place_calls.count(broker.place_calls[0]) == 1
    clock.advance(timedelta(minutes=9))
    assert engine.reconcile() is Verdict.SUSPEND  # the claim never showed up


@pytest.mark.parametrize(
    "bad",
    [
        RuntimeError("bug"),
        {"AAA": float("nan")},
        {"AAA": True},
        {"ZZZ": 0.04},  # outside the universe
        {"aaa": 0.04},
        {"AAA": 1.5},
        [("AAA", 0.04)],
    ],
)
def test_bad_strategy_output_places_nothing_and_does_not_halt(tmp_path: Path, bad: object) -> None:
    engine, broker, _ = make(tmp_path, Fixed(bad))
    report = engine.run_session()
    assert report.status == "strategy_error"
    assert broker.orders == [] and engine.status().status is EngineStatus.ACTIVE
    assert "strategy_error" in kinds(engine)


@pytest.mark.parametrize(
    "judgment",
    [
        JudgeDecision(gross_scale=2.0),
        JudgeDecision(gross_scale=0.7),
        JudgeDecision(pause=True),
        RuntimeError("model down"),
        "not a judgment",
    ],
)
def test_judge_cannot_add_risk_and_failure_pauses(tmp_path: Path, judgment: object) -> None:
    def judge(ctx: JudgeContext) -> JudgeDecision:
        if isinstance(judgment, Exception):
            raise judgment
        return judgment  # type: ignore[return-value]

    engine, broker, _ = make(tmp_path, judge=judge)
    report = engine.run_session()
    assert broker.orders == [] and report.status == "no_orders"


def test_judge_veto_and_half_scale(tmp_path: Path) -> None:
    judge = lambda ctx: JudgeDecision(vetoes=frozenset({"BBB", "ZZZ"}), gross_scale=0.5)  # noqa: E731
    engine, broker, _ = make(tmp_path, judge=judge)
    engine.run_session()
    assert broker.positions == {"AAA": 40, "CCC": 18}


def test_audit_shrink_that_grows_is_rejected(tmp_path: Path) -> None:
    def grow(ctx: AuditContext) -> AuditDecision:
        return AuditDecision(
            {o.intent_id: OrderVerdict(AuditAction.SHRINK, o.quantity + 5) for o in ctx.orders}
        )

    engine, broker, _ = make(tmp_path, auditor=grow)
    report = engine.run_session()
    assert broker.orders == [] and set(report.rejected.values()) == {"audit_invalid"}


def test_audit_shrink_and_reject(tmp_path: Path) -> None:
    def audit(ctx: AuditContext) -> AuditDecision:
        verdicts = {}
        for o in ctx.orders:
            if o.symbol == "AAA":
                verdicts[o.intent_id] = OrderVerdict(AuditAction.SHRINK, 20)
            elif o.symbol == "BBB":
                verdicts[o.intent_id] = OrderVerdict(AuditAction.REJECT)
            else:
                verdicts[o.intent_id] = OrderVerdict(AuditAction.APPROVE)
        return AuditDecision(verdicts)

    engine, broker, _ = make(tmp_path, auditor=audit)
    report = engine.run_session()
    assert broker.positions == {"AAA": 20, "CCC": 37}
    # Every shrink is reported with the planned and approved quantity, and audited.
    (shrink,) = report.shrunk.values()
    assert (shrink["symbol"], shrink["planned"], shrink["approved"]) == ("AAA", 80, 20)
    assert "auditor shrank BUY AAA 80 -> 20" in report.summary()
    (plan,) = [e for e in engine.state.events() if e.kind == "plan"]
    assert [s["approved"] for s in plan.detail["shrunk"].values()] == [20]


def test_auditor_failure_rejects_everything(tmp_path: Path) -> None:
    def audit(ctx: AuditContext) -> AuditDecision:
        raise ConnectionError("model down")

    engine, broker, _ = make(tmp_path, auditor=audit)
    report = engine.run_session()
    assert broker.orders == [] and set(report.rejected.values()) == {"audit_reject"}


def test_unauthorised_order_kills_and_only_a_human_resumes(tmp_path: Path) -> None:
    engine, broker, clock = make(tmp_path)
    broker.rogue_order("AAA", 10)
    assert engine.run_session().status == "halted"
    assert engine.status().status is EngineStatus.KILLED
    clock.advance(timedelta(minutes=1))
    assert engine.run_session().status == "halted"  # still halted, nothing new sent
    assert len(broker.orders) == 1
    broker.close_session(MON)
    clock.set(at(MON + timedelta(days=1)))
    engine.resume(by="owner", reason="stray order expired")
    assert engine.run_session().status == "traded"


def test_unexplained_cash_drop_suspends(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    broker.cash -= 250
    assert engine.run_session().status == "halted"
    assert engine.status().status is EngineStatus.SUSPENDED and broker.orders == []


def test_overnight_financing_is_inferred_within_cap(tmp_path: Path) -> None:
    engine, broker, clock = make(tmp_path, Fixed({"AAA": -0.04}))
    broker.financing_rate = Decimal("0.05")
    assert engine.run_session().status == "traded"
    broker.close_session(MON)
    clock.set(at(MON, 16, 30))
    assert engine.end_of_day() is Verdict.CLEAN
    assert broker.advance_day(1) > 0
    clock.set(at(MON + timedelta(days=1)))
    report = engine.run_session()
    assert report.guard[0] == "pre-trade clean", report.summary()
    events = [e for e in engine.state.events() if e.kind == "cash_adjustment"]
    assert events[-1].detail["kind"] == "financing"


def test_open_orders_block_new_orders(tmp_path: Path) -> None:
    engine, broker, clock = make(tmp_path)
    broker.hold("AAA")
    engine.run_session()
    clock.advance(timedelta(minutes=1))
    report = engine.run_session()
    assert report.status == "no_orders" and "still open" in report.reason
    assert len(broker.orders) == 3


def test_unknown_status_with_no_fill_blocks_but_does_not_halt(tmp_path: Path) -> None:
    engine, broker, clock = make(tmp_path)
    broker.hold("AAA")
    broker.unknown_status("AAA", "status_code_11")
    report = engine.run_session()
    assert report.guard == ["pre-trade clean", "post-trade clean"]
    clock.advance(timedelta(minutes=1))
    assert engine.run_session().reason == "orders from this session are still open"
    broker.close_session(MON)
    clock.set(at(MON, 16, 30))
    # Still reported with a status nobody knows after the close: it may still trade, so
    # it is never assumed expired. End of day suspends.
    assert engine.end_of_day() is Verdict.SUSPEND
    assert "still open (unknown_unfilled)" in engine.status().reason


def test_stale_quote_withholds_that_order_only(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    broker.stale_quotes("BBB", timedelta(minutes=10))
    report = engine.run_session()
    assert broker.positions == {"AAA": 80, "CCC": 37}
    assert "BBB" not in report.targets or "BBB" not in {o["symbol"] for o in report.priced}


def test_broker_refusal_affects_only_that_order(tmp_path: Path) -> None:
    engine, broker, clock = make(tmp_path)
    broker.refuse(symbol="BBB")
    report = engine.run_session()
    assert set(broker.positions) == {"AAA", "CCC"}
    assert report.guard[-1] == "post-trade clean"
    clock.advance(timedelta(minutes=30))  # refused claims never become missing fills
    assert engine.reconcile() is Verdict.CLEAN
    refused = [c for c in engine.claims.claims() if c.symbol == "BBB"]
    assert engine.claims.latest_status(refused[0].intent_id) is SubmitStatus.REJECTED_BY_BROKER


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    before = kinds(engine)
    report = engine.run_session(dry_run=True)
    assert report.status == "dry_run" and len(report.priced) == 3 and broker.orders == []
    assert kinds(engine) == before and engine.claims.claims() == []


def test_weekend_and_after_close_are_skipped(tmp_path: Path) -> None:
    engine, _, clock = make(tmp_path)
    clock.set(at(date(2026, 12, 12)))  # Saturday
    assert engine.run_session().status == "skipped"
    clock.set(at(MON, 16, 1))
    assert engine.run_session().reason == "session already closed"


def test_halted_engine_places_nothing(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    engine.state.halt(EngineStatus.SUSPENDED, "test")
    assert engine.run_session().status == "halted" and broker.orders == []


def test_state_is_bound_to_one_account(tmp_path: Path) -> None:
    engine, _, clock = make(tmp_path)
    other = SimulatedBroker(account_id="acc-2", prices=PRICES, clock=clock)
    with pytest.raises(StateError):
        Engine(Fixed(), other, engine.claims, engine.state, clock=clock).run_session()
    with pytest.raises(StateError):
        engine.initialise()


def test_history_reaches_the_strategy_without_lookahead(tmp_path: Path) -> None:
    seen: dict[str, object] = {}

    class Peek(Fixed):
        def target_weights(self, ctx):  # type: ignore[no-untyped-def]
            seen["closes"] = ctx.history("AAA", 3)
            return {}

    data = InMemoryMarketData({"AAA": {MON - timedelta(days=d): 100.0 + d for d in range(6)}})
    engine, _, _ = make(tmp_path, Peek(), data=data)
    engine.run_session()
    assert seen["closes"] == (103.0, 102.0, 101.0)  # strictly before today, oldest first


def test_broker_unavailable_means_no_orders_no_halt(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    broker.fail_reads(1)
    report = engine.run_session()
    assert report.status == "no_orders" and engine.status().status is EngineStatus.ACTIVE


def test_preflight_is_read_only(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    before = kinds(engine)
    report = engine.preflight()
    assert report.ok, report.summary()
    broker.cash -= 100  # a break the guard would suspend on
    broker.stale_quotes("AAA", timedelta(minutes=10))
    report = engine.preflight()
    failed = {c.name for c in report.checks if not c.ok}
    assert failed == {"reconcile", "quotes"}
    assert kinds(engine) == before and engine.status().status is EngineStatus.ACTIVE


def test_preflight_reports_halt_and_unreachable_broker(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    engine.state.halt(EngineStatus.SUSPENDED, "x")
    broker.fail_reads(1)
    failed = {c.name for c in engine.preflight().checks if not c.ok}
    assert failed == {"halt", "broker"}
    claims, state = open_state_folder(tmp_path / "fresh")
    fresh = Engine(Fixed(), broker, claims, state).preflight()
    assert not fresh.ok and fresh.checks[0].name == "account"


def test_cancel_only_claimed_orders(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    broker.hold("AAA")
    engine.run_session()
    ours = next(o for o in broker.orders if o.symbol == "AAA")
    rogue = broker.rogue_order("BBB", 1)
    with pytest.raises(CancelRefusedError):
        engine.cancel(rogue)
    with pytest.raises(CancelRefusedError):
        engine.cancel("no-such-order")
    assert broker.cancel_calls == []
    assert engine.cancel(ours.order_id).status is SubmitStatus.SUBMITTED
    assert broker.cancel_calls == [ours.order_id]
    assert "cancel_refused" in kinds(engine) and "cancel" in kinds(engine)


def test_large_universe_review_is_chunked(tmp_path: Path) -> None:
    symbols = tuple(f"S{i:02d}" for i in range(50))
    seen: list[int] = []

    class Wide(Fixed):
        universe = symbols

    def judge(ctx: JudgeContext) -> JudgeDecision:
        seen.append(len(ctx.scope))
        return JudgeDecision()

    engine, broker, _ = make(tmp_path, Wide({s: 0.01 for s in symbols}), judge=judge)
    broker.set_prices({s: 20 for s in symbols})
    engine.run_session()
    assert seen == [40, 10]


def test_manual_cash_correction_is_recorded(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    broker.cash -= 250
    assert engine.reconcile() is Verdict.SUSPEND
    engine.record_cash_correction("250", by="owner", reason="wire fee charged by broker")
    engine.resume(by="owner", reason="booked the wire fee")
    assert engine.reconcile() is Verdict.CLEAN


def test_quotes_stamped_after_the_session_started_are_fresh(tmp_path: Path) -> None:
    """With a clock that moves on every read (like the wall clock), a quote stamped
    after the engine first read the time is still fresh: its age is measured when it
    arrives, not from the start of the session."""

    class Ticking:
        def __init__(self) -> None:
            self.now = at(MON)

        def __call__(self) -> datetime:
            self.now += timedelta(milliseconds=1)
            return self.now

    clock = Ticking()
    broker = SimulatedBroker(account_id="acc-1", prices=dict(PRICES), clock=clock)
    claims, state = open_state_folder(tmp_path / "state", clock=clock)
    engine = Engine(Fixed(), broker, claims, state, clock=clock)
    engine.initialise()
    assert engine.preflight().ok
    report = engine.run_session()
    assert report.status == "traded", report.summary()
    assert len(broker.orders) == 3

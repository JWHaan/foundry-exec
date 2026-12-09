"""The engine's guarantees, end to end, against the paper simulator."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from foundry_exec import Engine, EngineStatus, InMemoryMarketData, JsonReviewer, StateError, StateStore
from foundry_exec.brokers.paper import PaperBroker
from foundry_exec.core.gate import Judgment, Verdict
from foundry_exec.core.recon import ET
from foundry_exec.demo import run as run_demo

MON = date(2026, 12, 7)
PRICES = {"AAA": 50.0, "BBB": 120.0, "CCC": 80.0}


class Clock:
    def __init__(self, day: date = MON) -> None:
        self.now = datetime.combine(day, time(10, 0), ET)

    def __call__(self) -> datetime:
        return self.now


class Fixed:
    name = "fixed"
    universe = ("AAA", "BBB", "CCC")

    def __init__(self, targets: object = None) -> None:
        self.targets = {"AAA": 0.04, "BBB": 0.04, "CCC": 0.03} if targets is None else targets

    def target_weights(self, ctx):  # type: ignore[no-untyped-def]
        if isinstance(self.targets, Exception):
            raise self.targets
        return self.targets


def make(tmp_path: Path, strategy: object = None, **kw):  # type: ignore[no-untyped-def]
    clock = Clock()
    broker = PaperBroker(account_id="acc-1", prices=dict(PRICES), clock=clock, fee_per_order=0.99)
    store = StateStore(tmp_path / "state")
    engine = Engine(strategy or Fixed(), broker, store, clock=clock, **kw)
    engine.initialise()
    return engine, broker, store, clock


def sent(broker: PaperBroker) -> list[str]:
    return [str(o["text"]) for o in broker.orders]


def test_happy_path_trades_and_reconciles_clean(tmp_path: Path) -> None:
    engine, broker, store, _ = make(tmp_path)
    report = engine.run_session()
    assert report.status == "traded"
    assert report.guard == ["pre-trade clean", "post-trade clean"]
    assert {o["symbol"] for o in broker.orders} == {"AAA", "BBB", "CCC"}
    assert broker.positions == {"AAA": 80, "BBB": 33, "CCC": 37}
    assert store.halt_state().status is EngineStatus.ACTIVE
    assert any(kind == "cash_adjustment" for _, kind, _ in store.events())  # fees explained


def test_rerunning_a_session_never_sends_an_intent_twice(tmp_path: Path) -> None:
    engine, broker, _, clock = make(tmp_path)
    engine.run_session()
    clock.now += timedelta(minutes=5)
    second = engine.run_session()
    assert second.status == "no_orders"
    texts = sent(broker)
    assert len(texts) == len(set(texts)) == 3


def test_lost_reply_is_uncertain_never_resent_and_reconciled(tmp_path: Path) -> None:
    engine, broker, _, clock = make(tmp_path)
    broker.lose_next_replies = 1
    report = engine.run_session()
    assert "uncertain" in report.results.values()
    assert report.guard[-1] == "post-trade clean"
    clock.now += timedelta(minutes=5)
    engine.run_session()
    assert len(sent(broker)) == len(set(sent(broker)))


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
    engine, broker, store, _ = make(tmp_path, Fixed(bad))
    report = engine.run_session()
    assert report.status == "strategy_error"
    assert broker.orders == []
    assert store.halt_state().status is EngineStatus.ACTIVE


class Reviewer:
    def __init__(self, judgment: object = None, audit: object = None) -> None:
        self.judgment, self.verdicts = judgment, audit

    def judge(self, ctx, targets):  # type: ignore[no-untyped-def]
        if isinstance(self.judgment, Exception):
            raise self.judgment
        return self.judgment if self.judgment is not None else Judgment()

    def audit(self, ctx, intents):  # type: ignore[no-untyped-def]
        if callable(self.verdicts):
            return self.verdicts(intents)
        return {i.intent_id: Verdict("approve") for i in intents}


@pytest.mark.parametrize(
    "judgment", [Judgment(gross_scale=2.0), Judgment(gross_scale=0.7), Judgment(pause=True),
                 RuntimeError("model down"), "not a judgment"],
)  # fmt: skip
def test_reviewer_cannot_add_risk_and_failure_pauses(tmp_path: Path, judgment: object) -> None:
    engine, broker, _, _ = make(tmp_path, reviewer=Reviewer(judgment))
    engine.run_session()
    assert broker.orders == []


def test_reviewer_veto_and_half_scale(tmp_path: Path) -> None:
    engine, broker, _, _ = make(
        tmp_path, reviewer=Reviewer(Judgment(vetoes=frozenset({"BBB"}), gross_scale=0.5))
    )
    engine.run_session()
    assert broker.positions == {"AAA": 40, "CCC": 18}


def test_audit_shrink_that_grows_is_rejected(tmp_path: Path) -> None:
    grow = lambda intents: {i.intent_id: Verdict("shrink", i.quantity + 5) for i in intents}  # noqa: E731
    engine, broker, _, _ = make(tmp_path, reviewer=Reviewer(audit=grow))
    report = engine.run_session()
    assert broker.orders == [] and set(report.rejected.values()) == {"audit_invalid"}


def test_json_reviewer_fails_closed(tmp_path: Path) -> None:
    engine, broker, _, _ = make(tmp_path, reviewer=JsonReviewer(lambda prompt: "sure! buy more"))
    engine.run_session()
    assert broker.orders == []


def test_json_reviewer_veto_and_audit(tmp_path: Path) -> None:
    def model(prompt: str) -> str:
        if "audit" in prompt:
            ids = [line.split(":")[0].strip("- ") for line in prompt.splitlines() if line.startswith("- intent_")]
            return json.dumps({i: {"verdict": "approve"} for i in ids})
        return '```json\n{"vetoes": ["CCC"], "gross_scale": 1.0, "pause": false}\n```'

    engine, broker, _, _ = make(tmp_path, reviewer=JsonReviewer(model))
    engine.run_session()
    assert set(broker.positions) == {"AAA", "BBB"}


def test_unauthorised_order_kills_and_only_a_human_resumes(tmp_path: Path) -> None:
    engine, broker, store, clock = make(tmp_path)
    broker.inject_order("AAA", 10)
    assert engine.run_session().status == "halted"
    assert store.halt_state().status is EngineStatus.KILLED
    store.halt(EngineStatus.SUSPENDED, "automation tries to soften a kill")
    assert store.halt_state().status is EngineStatus.KILLED
    with pytest.raises(ValueError):
        store.halt(EngineStatus.ACTIVE, "automation tries to resume")
    clock.now += timedelta(minutes=1)
    assert engine.run_session().status == "halted"  # still halted, nothing new sent
    assert len(broker.orders) == 1
    with pytest.raises(ValueError):
        store.resume(by="", reason="")
    broker.close_session(MON)
    clock.now = datetime.combine(MON + timedelta(days=1), time(10, 0), ET)
    store.resume(by="owner", reason="stray order cancelled")
    assert engine.run_session().status == "traded"


def test_unexplained_cash_drop_suspends(tmp_path: Path) -> None:
    engine, broker, store, _ = make(tmp_path)
    broker.cash -= 250.0
    assert engine.run_session().status == "halted"
    assert store.halt_state().status is EngineStatus.SUSPENDED
    assert broker.orders == []


def test_working_orders_block_new_orders(tmp_path: Path) -> None:
    engine, broker, _, clock = make(tmp_path)
    engine.run_session()
    broker.orders[0]["state"] = "working"  # pretend one is still resting
    broker.orders[0]["filled"], broker.orders[0]["avg"] = 0.0, None
    broker.positions.pop(str(broker.orders[0]["symbol"]))
    broker.cash += 0  # positions now disagree with the ledger's stored fill
    clock.now += timedelta(minutes=1)
    report = engine.run_session()
    assert report.status in ("no_orders", "halted")
    assert len(broker.orders) == 3


def test_dry_run_sends_nothing(tmp_path: Path) -> None:
    engine, broker, _, _ = make(tmp_path)
    report = engine.run_session(dry_run=True)
    assert report.status == "dry_run" and len(report.priced) == 3 and broker.orders == []


def test_weekend_is_skipped(tmp_path: Path) -> None:
    engine, broker, _, clock = make(tmp_path)
    clock.now = datetime.combine(date(2026, 12, 12), time(10, 0), ET)  # Saturday
    assert engine.run_session().status == "skipped"


def test_state_folder_is_bound_to_one_account(tmp_path: Path) -> None:
    engine, broker, store, clock = make(tmp_path)
    other = PaperBroker(account_id="acc-2", prices=dict(PRICES), clock=clock)
    with pytest.raises(StateError):
        Engine(Fixed(), other, store, clock=clock).run_session()
    with pytest.raises(StateError):
        engine.initialise()  # initialise once only


def test_history_reaches_the_strategy_without_lookahead(tmp_path: Path) -> None:
    seen: dict[str, object] = {}

    class Peek(Fixed):
        def target_weights(self, ctx):  # type: ignore[no-untyped-def]
            seen["closes"] = ctx.history("AAA", 3)
            return {}

    data = InMemoryMarketData({"AAA": [(MON - timedelta(days=d), 100.0 + d) for d in range(0, 6)]})
    engine, _, _, _ = make(tmp_path, Peek(), data=data)
    engine.run_session()
    assert seen["closes"] == (103.0, 102.0, 101.0)  # strictly before today, oldest first


def test_demo_week(tmp_path: Path) -> None:
    result = run_demo(tmp_path / "demo", quiet=True)
    statuses = result["statuses"]
    assert statuses["day3"] == "strategy_error"
    assert statuses["day4"] == "halted" and statuses["day5"] == "halted"
    assert result["unclaimed"] == 1 and result["max_resend"] == 1

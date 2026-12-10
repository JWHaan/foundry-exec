"""Reviewers can only remove risk, fail conservatively, and see capped, chunked input."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable
from dataclasses import fields
from pathlib import Path

import pytest

from foundry_exec.core.broker import Broker
from foundry_exec.core.claims import ClaimStore
from foundry_exec.core.gate import OrderGate, RiskLimits
from foundry_exec.core.review import (
    MAX_REVIEW_ITEMS,
    AuditAction,
    AuditContext,
    AuditDecision,
    JudgeContext,
    JudgeDecision,
    OrderVerdict,
    parse_audit_json,
    parse_judge_json,
    run_judge,
)
from foundry_exec.core.store import EngineState, EngineStatus
from tests.invariants.helpers import MON, TARGETS, Targets, World, at, world

#: The default world sizes to these quantities.
SIZED = {"AAA": 80, "BBB": 33, "CCC": 37}


def _sent(w: World) -> dict[str, int]:
    return {o.symbol: int(o.qty) for o in w.broker.orders}


def test_reviewer_cannot_add_names_or_enlarge_orders(tmp_path: Path) -> None:
    contexts: list[object] = []

    def judge(ctx: JudgeContext) -> JudgeDecision:
        contexts.append(ctx)
        with pytest.raises(TypeError):
            ctx.targets["ZZZ"] = 0.05  # type: ignore[index]
        # Vetoing a name that is not a target cannot add it; vetoing BBB removes it.
        return JudgeDecision(vetoes=frozenset({"ZZZ", "BBB"}), gross_scale=1.0)

    def auditor(ctx: AuditContext) -> AuditDecision:
        contexts.append(ctx)
        verdicts = {"intent_made_up_by_the_reviewer": OrderVerdict(AuditAction.APPROVE)}
        for order in ctx.orders:
            if order.symbol == "AAA":  # "shrink" to a larger size
                verdicts[order.intent_id] = OrderVerdict(AuditAction.SHRINK, order.quantity + 50)
            elif order.symbol == "CCC":  # a genuine shrink
                verdicts[order.intent_id] = OrderVerdict(AuditAction.SHRINK, 10)
        return AuditDecision(verdicts)

    w = world(tmp_path, judge=judge, auditor=auditor)
    report = w.engine.run_session()
    assert _sent(w) == {"CCC": 10}
    assert set(w.broker.place_calls) <= {c.intent_id for c in w.claims.claims(MON)}
    assert "intent_made_up_by_the_reviewer" not in w.broker.place_calls
    assert sorted(report.rejected.values()) == ["audit_invalid", "vetoed"]

    # Every enlarging or malformed verdict is refused by the gate itself.
    gate = w.engine.gate
    intents = w.engine.gate.plan(
        session=MON,
        targets=TARGETS,
        positions={},
        prices={s: p for s, p in w.broker.prices.items()},
        book_value=w.broker.cash,
        judgment=JudgeDecision(),
        tradable=SIZED,
    ).intents
    order = intents[0]
    for verdict in (
        OrderVerdict(AuditAction.SHRINK, order.quantity),  # not strictly smaller
        OrderVerdict(AuditAction.SHRINK, order.quantity + 1),
        OrderVerdict(AuditAction.SHRINK, 0),
        OrderVerdict(AuditAction.SHRINK, -5),
        OrderVerdict(AuditAction.SHRINK, 2.5),  # type: ignore[arg-type]
        OrderVerdict(AuditAction.SHRINK, True),
        OrderVerdict(AuditAction.APPROVE, order.quantity * 2),  # approve can't resize
        OrderVerdict("enlarge", order.quantity * 2),  # type: ignore[arg-type]
        "approve",
    ):
        decision = gate.enforce_audit([order], {order.intent_id: verdict})  # type: ignore[dict-item]
        assert decision.allowed == (), verdict
    # A judge scale above 1 is never applied.
    for scale in (2.0, 1.5, 0.7):
        plan = gate.plan(
            session=MON,
            targets=TARGETS,
            positions={},
            prices=dict(w.broker.prices),
            book_value=w.broker.cash,
            judgment=JudgeDecision(gross_scale=scale),
            tradable=SIZED,
        )
        assert plan.intents == ()

    # Reviewers get read-only views and nothing that reaches the broker or stores.
    forbidden = (Broker, ClaimStore, OrderGate, EngineState)
    for ctx in contexts:
        for item in fields(ctx):  # type: ignore[arg-type]
            value = getattr(ctx, item.name)
            assert not isinstance(value, forbidden), item.name
            assert not callable(value), item.name
        with pytest.raises(AttributeError):
            ctx.book_value = 1e12  # type: ignore[attr-defined]


def _hangs(ctx: object) -> object:
    time.sleep(2)
    return JudgeDecision()


def _raises(exc: Exception) -> Callable[[object], object]:
    def reviewer(ctx: object) -> object:
        raise exc

    return reviewer


def _judge_fails_on_chunk_two(ctx: JudgeContext) -> JudgeDecision:
    if ctx.chunk == 2:
        raise ValueError("chunk 2 came back malformed")
    return JudgeDecision()


JUDGE_FAILURES: dict[str, Callable[[JudgeContext], object]] = {
    "raises": _raises(ConnectionError("model down")),
    "returns-none": lambda ctx: None,
    "returns-a-dict": lambda ctx: {"vetoes": [], "gross_scale": 1.0, "pause": False},
    "bad-scale": lambda ctx: JudgeDecision(gross_scale=0.75),
    "bad-pause": lambda ctx: JudgeDecision(pause="no"),  # type: ignore[arg-type]
    "bad-veto": lambda ctx: JudgeDecision(vetoes=frozenset({1})),  # type: ignore[arg-type]
    # A bare string would become a set of letters ({"B"}): refused, never read that way.
    "veto-string": lambda ctx: JudgeDecision(vetoes="AAA"),  # type: ignore[arg-type]
    "veto-not-a-symbol": lambda ctx: JudgeDecision(vetoes=frozenset({"buy less AAA"})),
    "bad-reason": lambda ctx: JudgeDecision(reason=["looks fine"]),  # type: ignore[arg-type]
    "malformed-json": lambda ctx: parse_judge_json('{"vetoes": [], "gross_scale": 1.0}'),
    "hangs": _hangs,
}
AUDIT_FAILURES: dict[str, Callable[[AuditContext], object]] = {
    "raises": _raises(TimeoutError("model timed out")),
    "returns-none": lambda ctx: None,
    "answers-nobody": lambda ctx: AuditDecision({}),
    "answers-some": lambda ctx: AuditDecision({ctx.scope[0]: OrderVerdict(AuditAction.APPROVE)}),
    "wrong-verdict-type": lambda ctx: AuditDecision(
        {i: "approve" for i in ctx.scope}  # type: ignore[misc]
    ),
    "malformed-json": lambda ctx: parse_audit_json("not json"),
    "hangs": _hangs,
}
CASES = (
    [("judge", name) for name in JUDGE_FAILURES]
    + [("auditor", name) for name in AUDIT_FAILURES]
    + [("judge", "one-chunk-of-three-fails")]
)


@pytest.mark.parametrize(("role", "case"), CASES, ids=[f"{r}-{c}" for r, c in CASES])
def test_reviewer_failure_falls_back_conservatively(tmp_path: Path, role: str, case: str) -> None:
    if case == "one-chunk-of-three-fails":
        # Most restrictive wins: one failed chunk pauses the whole session.
        w = _wide_world(tmp_path, 100, judge=_judge_fails_on_chunk_two)
        report = w.engine.run_session()
        assert report.review[0].startswith("judge chunk 2/3: ValueError")
        assert report.reason == "judge paused the session"
        assert w.broker.place_calls == []
        return
    if role == "judge":
        w = world(tmp_path, judge=JUDGE_FAILURES[case], review_timeout=0.2)
        report = w.engine.run_session()
        # The judge pauses: no orders at all.
        assert report.status == "no_orders" and report.reason == "judge paused the session"
        assert report.planned == 0
        assert any(line.startswith("judge chunk 1/1") for line in report.review)
    else:
        w = world(tmp_path, auditor=AUDIT_FAILURES[case], review_timeout=0.2)
        report = w.engine.run_session()
        # The auditor rejects every order it was shown.
        assert report.planned == 3
        assert list(report.rejected.values()) == ["audit_reject"] * 3
        assert any(line.startswith("audit chunk 1/1") for line in report.review)
    assert w.broker.place_calls == []
    assert w.engine.status().status is EngineStatus.ACTIVE  # a fallback is not a halt


def _wide_world(tmp_path: Path, count: int, **kw: object) -> World:
    universe = tuple(f"N{i:03d}" for i in range(count))
    targets = {s: (0.009 if i % 2 == 0 else -0.009) for i, s in enumerate(universe)}
    limits = RiskLimits(max_turnover=2.0, max_orders_per_session=150)
    return world(
        tmp_path,
        Targets(targets, universe),
        prices=dict.fromkeys(universe, 30),
        limits=limits,
        **kw,  # type: ignore[arg-type]
    )


def test_reviewer_input_is_capped_and_chunked(tmp_path: Path) -> None:
    judge_calls: list[JudgeContext] = []
    audit_calls: list[AuditContext] = []

    def judge(ctx: JudgeContext) -> JudgeDecision:
        judge_calls.append(ctx)
        # It tries to veto names from outside its chunk: those are ignored.
        return JudgeDecision(vetoes=frozenset({"N000", "N099"}))

    def auditor(ctx: AuditContext) -> AuditDecision:
        audit_calls.append(ctx)
        verdicts = {o.intent_id: OrderVerdict(AuditAction.APPROVE) for o in ctx.orders}
        if ctx.chunk == 2:  # loses one id from its scope: the whole chunk falls back
            verdicts.pop(ctx.scope[-1])
        return AuditDecision(verdicts)

    w = _wide_world(tmp_path, 100, judge=judge, auditor=auditor)
    report = w.engine.run_session()

    assert MAX_REVIEW_ITEMS == 40
    assert [len(c.targets) for c in judge_calls] == [40, 40, 20]
    assert [(c.chunk, c.chunks) for c in judge_calls] == [(1, 3), (2, 3), (3, 3)]
    for ctx in judge_calls:
        assert ctx.scope == tuple(sorted(ctx.targets))
    assert Counter(s for c in judge_calls for s in c.scope) == Counter(
        f"N{i:03d}" for i in range(100)
    )
    # N000 is in chunk 1's scope and N099 in chunk 3's: both vetoes count, nothing else.
    assert {s for s, why in report.rejected.items() if why == "vetoed"} == {"N000", "N099"}

    assert [len(c.orders) for c in audit_calls] == [40, 40, 18]
    assert all(c.scope == tuple(o.intent_id for o in c.orders) for c in audit_calls)
    chunk2 = set(audit_calls[1].scope)
    assert {i for i, why in report.rejected.items() if why == "audit_reject"} == chunk2
    assert any(line.startswith("audit chunk 2/3") for line in report.review)
    sent = set(w.broker.place_calls)
    assert sent == set(audit_calls[0].scope) | set(audit_calls[2].scope)
    assert len(sent) == 58

    # The cap is configurable downward per engine.
    small: list[int] = []
    w = _wide_world(
        tmp_path / "small",
        12,
        judge=lambda ctx: small.append(len(ctx.targets)) or JudgeDecision(),
        max_review_items=5,
    )
    w.engine.run_session()
    assert small == [5, 5, 2]
    # ... and never upward: a cap above MAX_REVIEW_ITEMS is refused outright.
    for too_many in (MAX_REVIEW_ITEMS + 1, 88, 0):
        with pytest.raises(ValueError, match="max_items"):
            _wide_world(tmp_path / f"cap-{too_many}", 1, max_review_items=too_many)

    # Chunk answers merge most-restrictively: smallest scale, union of in-scope vetoes.
    targets = {f"S{i:03d}": 0.001 for i in range(90)}
    merged = run_judge(
        lambda ctx: JudgeDecision(
            gross_scale=0.5 if ctx.chunk == 3 else 1.0,
            vetoes=frozenset({ctx.scope[0], "ZZZZ"}),  # ZZZZ is no target
        ),
        session=MON,
        now=at(MON),
        book_value=100000.0,
        targets=targets,
        positions={},
        prices={},
    )
    assert merged.calls == 3
    assert merged.decision.gross_scale == 0.5 and not merged.decision.pause
    assert merged.decision.vetoes == {"S000", "S040", "S080"}

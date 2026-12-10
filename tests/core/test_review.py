from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from foundry_exec.core.review import (
    AuditAction,
    AuditContext,
    AuditDecision,
    JudgeContext,
    JudgeDecision,
    OrderVerdict,
    audit_payload,
    chunked,
    judge_payload,
    parse_audit_json,
    parse_judge_json,
    run_audit,
    run_judge,
)
from foundry_exec.core.types import Intent, Side

DAY = date(2026, 11, 23)
NOW = datetime(2026, 11, 23, 14, tzinfo=UTC)
BASE = {"session": DAY, "now": NOW, "book_value": 100_000.0, "positions": {}, "prices": {}}


def targets(n: int) -> dict[str, float]:
    return {f"S{i:03d}": 0.01 for i in range(n)}


def intents(n: int) -> list[Intent]:
    return [
        Intent(f"intent_{i:03d}", DAY, f"S{i:03d}", Side.BUY, 10, Decimal(10)) for i in range(n)
    ]


def test_no_judge_approves_full_scale() -> None:
    result = run_judge(None, targets=targets(3), **BASE)  # type: ignore[arg-type]
    assert result.decision == JudgeDecision() and result.calls == 0


@pytest.mark.parametrize(
    "judge",
    [
        lambda ctx: (_ for _ in ()).throw(RuntimeError("model down")),
        lambda ctx: "not a decision",
        lambda ctx: JudgeDecision(gross_scale=0.7),
        lambda ctx: JudgeDecision(gross_scale=2.0),
        lambda ctx: JudgeDecision(pause="no"),  # type: ignore[arg-type]
        lambda ctx: JudgeDecision(vetoes=None),  # type: ignore[arg-type]
    ],
)
def test_judge_failure_pauses(judge: object) -> None:
    result = run_judge(judge, targets=targets(3), **BASE)  # type: ignore[arg-type]
    assert result.decision.pause and result.decision.gross_scale == 0.0
    assert len(result.fallbacks) == 1


def test_judge_timeout_pauses() -> None:
    def slow(ctx: JudgeContext) -> JudgeDecision:
        time.sleep(1)
        return JudgeDecision()

    result = run_judge(slow, targets=targets(1), timeout=0.05, **BASE)  # type: ignore[arg-type]
    assert result.decision.pause and "TimeoutError" in result.fallbacks[0]


def test_judge_is_chunked_and_merged_most_restrictively() -> None:
    seen: list[JudgeContext] = []

    def judge(ctx: JudgeContext) -> JudgeDecision:
        seen.append(ctx)
        assert len(ctx.targets) <= 40 and set(ctx.targets) == set(ctx.scope)
        if ctx.chunk == 2:
            return JudgeDecision(vetoes=frozenset({"S050", "ZZZZ", "S000"}), gross_scale=0.5)
        return JudgeDecision()

    result = run_judge(judge, targets=targets(88), **BASE)  # type: ignore[arg-type]
    assert [len(c.scope) for c in seen] == [40, 40, 8]
    assert {c.chunks for c in seen} == {3}
    # Vetoes outside a chunk's own scope are dropped; the smallest scale wins.
    assert result.decision.vetoes == frozenset({"S050"})
    assert result.decision.gross_scale == 0.5 and not result.decision.pause


def test_any_chunk_pause_pauses_everything() -> None:
    def judge(ctx: JudgeContext) -> JudgeDecision:
        if ctx.chunk == 3:
            raise ValueError("lost the scope list")
        return JudgeDecision()

    assert run_judge(judge, targets=targets(88), **BASE).decision.pause  # type: ignore[arg-type]


def test_judge_context_is_read_only() -> None:
    def judge(ctx: JudgeContext) -> JudgeDecision:
        ctx.targets["S000"] = 0.9  # type: ignore[index]
        return JudgeDecision()

    result = run_judge(judge, targets=targets(1), **BASE)  # type: ignore[arg-type]
    assert result.decision.pause  # the write raised, so the judge fell back


def test_no_auditor_approves_everything() -> None:
    result = run_audit(None, intents(3), **BASE)  # type: ignore[arg-type]
    assert {v.action for v in result.verdicts.values()} == {AuditAction.APPROVE}


def test_audit_chunks_and_coverage_fallback() -> None:
    def auditor(ctx: AuditContext) -> AuditDecision:
        assert len(ctx.orders) <= 40 and ctx.scope == tuple(o.intent_id for o in ctx.orders)
        ids = list(ctx.scope)
        if ctx.chunk == 2:
            ids = ids[:-1]  # forgot one: the whole chunk falls back to reject
        verdicts = {i: OrderVerdict(AuditAction.APPROVE) for i in ids}
        verdicts["intent_invented"] = OrderVerdict(AuditAction.APPROVE)
        return AuditDecision(verdicts)

    result = run_audit(auditor, intents(88), **BASE)  # type: ignore[arg-type]
    assert result.calls == 3 and len(result.fallbacks) == 1
    assert "intent_invented" not in result.verdicts
    actions = [result.verdicts[f"intent_{i:03d}"].action for i in range(88)]
    assert actions[:40] == [AuditAction.APPROVE] * 40
    assert actions[40:80] == [AuditAction.REJECT] * 40
    assert actions[80:] == [AuditAction.APPROVE] * 8


@pytest.mark.parametrize(
    "auditor",
    [
        lambda ctx: (_ for _ in ()).throw(RuntimeError("down")),
        lambda ctx: {"intent_000": "approve"},
        lambda ctx: None,
    ],
)
def test_audit_failure_rejects_its_chunk(auditor: object) -> None:
    result = run_audit(auditor, intents(2), **BASE)  # type: ignore[arg-type]
    assert {v.action for v in result.verdicts.values()} == {AuditAction.REJECT}


def test_malformed_single_verdict_rejects_only_that_order() -> None:
    def auditor(ctx: AuditContext) -> AuditDecision:
        return AuditDecision({"intent_000": "yes", "intent_001": OrderVerdict(AuditAction.APPROVE)})  # type: ignore[dict-item]

    result = run_audit(auditor, intents(2), **BASE)  # type: ignore[arg-type]
    assert result.verdicts["intent_000"].action is AuditAction.REJECT
    assert result.verdicts["intent_001"].action is AuditAction.APPROVE


def test_chunked() -> None:
    assert chunked([1, 2, 3], 2) == [(1, 2), (3,)]
    assert chunked([], 2) == [()]
    with pytest.raises(ValueError):
        chunked([1], 0)


def test_strict_json_parsers() -> None:
    decision = parse_judge_json(
        '```json\n{"vetoes": ["A"], "gross_scale": 0.5, "pause": false}\n```'
    )
    assert decision == JudgeDecision(frozenset({"A"}), 0.5, False)
    for bad in (
        "sure! buy more",
        '{"vetoes": [], "gross_scale": 0.7, "pause": false}',
        '{"vetoes": [], "gross_scale": 1.0}',
        '{"vetoes": [], "gross_scale": 1.0, "pause": false, "extra": 1}',
        '{"vetoes": "A", "gross_scale": 1.0, "pause": false}',
        "[1, 2]",
    ):
        with pytest.raises(ValueError):
            parse_judge_json(bad)
    audit = parse_audit_json('{"i1": {"action": "shrink", "qty": 3}, "i2": {"action": "reject"}}')
    assert audit.per_order["i1"] == OrderVerdict(AuditAction.SHRINK, 3)
    for bad in (
        '{"i1": {"action": "shrink"}}',
        '{"i1": {"action": "approve", "qty": 2}}',
        '{"i1": {"action": "buy_more"}}',
        '{"i1": "approve"}',
    ):
        with pytest.raises(ValueError):
            parse_audit_json(bad)


def test_payloads_are_json_ready() -> None:
    import json

    jctx = JudgeContext(DAY, NOW, 1000.0, {"A": 0.1}, {"A": 2}, {"A": 50.0}, ("A",))
    actx = AuditContext(DAY, NOW, 1000.0, tuple(intents(1)), {}, {}, ("intent_000",))
    assert json.loads(json.dumps(judge_payload(jctx)))["current_weights"] == {"A": 0.1}
    assert json.loads(json.dumps(audit_payload(actx)))["orders"][0]["reference_price"] == "10"


def test_judge_input_is_bounded_by_its_chunk_not_the_book() -> None:
    """A 3,000-name book with one target: each judge call carries only its own names
    (incident 2026-11-23), so the payload stays small whatever the book holds."""

    book = {f"H{i:04d}": 10 for i in range(3000)}
    marks = dict.fromkeys(book, 25.0) | {"S000": 10.0}
    seen: list[JudgeContext] = []

    def judge(ctx: JudgeContext) -> JudgeDecision:
        seen.append(ctx)
        return JudgeDecision()

    base = {**BASE, "positions": {**book, "S000": 5}, "prices": marks}
    run_judge(judge, targets=targets(1), **base)  # type: ignore[arg-type]
    (ctx,) = seen
    assert dict(ctx.positions) == {"S000": 5} and dict(ctx.prices) == {"S000": 10.0}
    assert ctx.held_outside_scope == 3000
    payload = judge_payload(ctx)
    assert payload["current_weights"] == {"S000": 0.0005}
    assert payload["other_holdings"] == 3000
    assert len(json.dumps(payload)) < 500


@pytest.mark.parametrize("vetoes", ["BBB", b"BBB"])
def test_a_bare_string_of_vetoes_is_refused_not_split_into_letters(vetoes: object) -> None:
    with pytest.raises(TypeError, match="not one string"):
        JudgeDecision(vetoes=vetoes)  # type: ignore[arg-type]
    result = run_judge(
        lambda ctx: JudgeDecision(vetoes=vetoes),  # type: ignore[arg-type]
        targets={"BBB": 0.01, "B": 0.01},
        **BASE,  # type: ignore[arg-type]
    )
    assert result.decision.pause and result.fallbacks  # malformed: the judge pauses


def test_a_judge_reason_that_is_not_text_pauses_instead_of_crashing() -> None:
    result = run_judge(
        lambda ctx: JudgeDecision(gross_scale=1.0, reason=["looks fine"]),  # type: ignore[arg-type]
        targets=targets(3),
        **BASE,  # type: ignore[arg-type]
    )
    assert result.decision.pause and "reason must be text" in result.fallbacks[0]

"""Replay of incident 2026-11-23 (Mon): a reviewer lost its scope, the cycle defaulted.

The Researcher seat was handed an 88-symbol scope in one call. Context compaction
dropped the scope list mid-scan, it resubmitted only 19 decisions, both submits failed
coverage and the whole outcome defaulted: entries froze, gross scale was capped at 0.5,
every name but AAPL (2 shares held, below minimum) was dropped, and the cycle sealed
with ``no_orders`` while the run exited 0, so nothing flagged it.

foundry-exec's answer, replayed here:

* no reviewer call ever carries more than ``MAX_REVIEW_ITEMS`` (40) names or orders, and
  the cap can be lowered but never raised;
* every chunk carries its own full scope list, so there is nothing to lose;
* a chunk that still misses ids falls back (rejects) for that chunk only, a failed judge
  chunk pauses (most restrictive wins), and every fallback is written to the session
  report and the audit log, so a degraded review is never silent.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from foundry_exec.core.gate import RiskLimits
from foundry_exec.core.review import (
    MAX_REVIEW_ITEMS,
    AuditAction,
    AuditContext,
    AuditDecision,
    JudgeContext,
    JudgeDecision,
    OrderVerdict,
    review_cap,
    run_audit,
    run_judge,
)
from foundry_exec.core.store import EngineStatus
from foundry_exec.core.strategy import StrategyContext
from tests.invariants.helpers import Targets, World, at, world

MON = date(2026, 11, 23)
#: The Researcher's scope on 11-23, and how many decisions it resubmitted after
#: compaction dropped the scope list.
SCOPE = 88
RESUBMITTED = 19
NAMES = tuple(f"R{i:03d}" for i in range(SCOPE))
#: AAPL was held, 2 shares, and planned below the minimum order size.
UNIVERSE = (*NAMES, "AAPL")
PRICES: dict[str, object] = {**dict.fromkeys(NAMES, 30), "AAPL": 230}


class CompactingResearcher:
    """A reviewer with a bounded context, modelled on the 11-23 Researcher.

    Up to ``context_limit`` items it answers for every one. Beyond that its context
    compacts: it loses the scope list and answers for only the first 19 items (as an
    auditor) or returns a malformed submit (as a judge).
    """

    def __init__(self, context_limit: int = 60) -> None:
        self.context_limit = context_limit
        self.judge_calls: list[JudgeContext] = []
        self.audit_calls: list[AuditContext] = []
        self.compactions = 0

    def judge(self, ctx: JudgeContext) -> JudgeDecision:
        self.judge_calls.append(ctx)
        if len(ctx.scope) > self.context_limit:
            self.compactions += 1
            raise ValueError("second submit malformed; safe default applied")
        return JudgeDecision()

    def audit(self, ctx: AuditContext) -> AuditDecision:
        self.audit_calls.append(ctx)
        scope = list(ctx.scope)
        if len(scope) > self.context_limit:
            self.compactions += 1
            scope = scope[:RESUBMITTED]
        return AuditDecision({iid: OrderVerdict(AuditAction.APPROVE) for iid in scope})


def _strategy(ctx: StrategyContext) -> dict[str, float]:
    # Alternate long/short 0.9% weights over the 88 names, and nudge AAPL up by one
    # share (230 of notional, below the 500 minimum), as the 11-23 planner did.
    targets = {s: (0.009 if i % 2 == 0 else -0.009) for i, s in enumerate(NAMES)}
    targets["AAPL"] = 3.5 * ctx.prices["AAPL"] / ctx.book_value
    return targets


def _monday(tmp_path: Path, **kw: object) -> World:
    return world(
        tmp_path,
        Targets(_strategy, UNIVERSE),
        prices=PRICES,
        positions={"AAPL": 2},
        start=at(MON, 9, 35),
        limits=RiskLimits(max_turnover=2.0, max_orders_per_session=150),
        **kw,  # type: ignore[arg-type]
    )


def test_incident_2026_11_23_reviewer_scope_loss_falls_back_and_chunks(tmp_path: Path) -> None:
    # 1. The 88-name call that lost its scope can no longer be made: the cap is 40 and
    #    cannot be raised, per engine or per call.
    assert MAX_REVIEW_ITEMS == 40
    for too_many in (SCOPE, MAX_REVIEW_ITEMS + 1, 0):
        with pytest.raises(ValueError):
            review_cap(too_many)
        with pytest.raises(ValueError):
            _monday(tmp_path / f"cap-{too_many}", max_review_items=too_many)
        with pytest.raises(ValueError):
            run_judge(
                lambda ctx: JudgeDecision(),
                session=MON,
                now=at(MON, 9, 35),
                book_value=100000.0,
                targets=dict.fromkeys(NAMES, 0.001),
                positions={},
                prices={},
                max_items=too_many,
            )
        with pytest.raises(ValueError):
            run_audit(
                None,
                (),
                session=MON,
                now=at(MON, 9, 35),
                book_value=100000.0,
                positions={},
                prices={},
                max_items=too_many,
            )

    # 2. The same reviewer, through the engine: it is shown at most 40 items a call,
    #    each with its full scope, so it never compacts and every name is reviewed.
    researcher = CompactingResearcher()
    w = _monday(tmp_path / "chunked", judge=researcher.judge, auditor=researcher.audit)
    report = w.engine.run_session()
    assert researcher.compactions == 0
    assert [len(c.scope) for c in researcher.judge_calls] == [40, 40, 9]  # 88 names + AAPL
    assert [len(c.scope) for c in researcher.audit_calls] == [40, 40, 8]  # 88 orders
    for ctx in researcher.judge_calls:
        assert ctx.scope == tuple(sorted(ctx.targets)) and ctx.chunks == 3
    for audit_ctx in researcher.audit_calls:
        assert audit_ctx.scope == tuple(o.intent_id for o in audit_ctx.orders)
    reviewed = Counter(s for c in researcher.judge_calls for s in c.scope)
    assert reviewed == Counter(UNIVERSE)  # every name exactly once, none lost
    audited = Counter(i for c in researcher.audit_calls for i in c.scope)
    assert len(audited) == SCOPE and set(audited.values()) == {1}
    assert report.review == []  # no fallback anywhere
    assert report.status == "traded" and len(w.broker.place_calls) == SCOPE
    assert report.rejected == {"AAPL": "below_rebalance_band"}
    assert report.guard == ["pre-trade clean", "post-trade clean"]

    # 3. A reviewer that loses scope even inside one 40-item chunk (it answers for 19)
    #    costs that chunk only: its 40 orders are rejected, the other 48 trade. The
    #    cycle is not defaulted wholesale, and the fallback is on the record.
    def loses_chunk_two(ctx: AuditContext) -> AuditDecision:
        scope = ctx.scope[:RESUBMITTED] if ctx.chunk == 2 else ctx.scope
        return AuditDecision({iid: OrderVerdict(AuditAction.APPROVE) for iid in scope})

    w = _monday(tmp_path / "partial", auditor=loses_chunk_two)
    report = w.engine.run_session()
    (fallback,) = report.review
    assert fallback == "audit chunk 2/3: ValueError: no verdict for 21 of 40 orders"
    fell_back = {iid for iid, why in report.rejected.items() if why == "audit_reject"}
    assert len(fell_back) == 40
    assert len(w.broker.place_calls) == SCOPE - 40
    assert fell_back.isdisjoint(w.broker.place_calls)
    plan = next(e for e in w.state.events() if e.kind == "plan")
    assert plan.detail["review"] == [fallback]  # visible in the audit log
    assert w.engine.status().status is EngineStatus.ACTIVE  # a fallback is not a halt

    # 4. A judge chunk that fails pauses the whole session (most restrictive), and the
    #    report says why instead of sealing a silent "no orders".
    def judge_fails_on_chunk_three(ctx: JudgeContext) -> JudgeDecision:
        if ctx.chunk == 3:
            raise ValueError("second submit malformed; safe default applied")
        return JudgeDecision(gross_scale=0.5)

    w = _monday(tmp_path / "judge", judge=judge_fails_on_chunk_three)
    report = w.engine.run_session()
    assert report.status == "no_orders" and report.reason == "judge paused the session"
    assert report.review[0] == (
        "judge chunk 3/3: ValueError: second submit malformed; safe default applied"
    )
    assert w.broker.place_calls == []
    plan = next(e for e in w.state.events() if e.kind == "plan")
    assert plan.detail["gross_scale"] == 0.0 and report.review[0] in plan.detail["review"]

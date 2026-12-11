"""Targeted regression tests for the five v0.1.2 fixes:

1. R9: Late-fill fee evidence preserved across catch-up (engine.py, recon.py)
2. R10: Auditor chunk symbol scoping (core/review.py)
3. Per-session max_turnover accumulation across invocations (core/gate.py)
4. EngineState.ledger() bulk latest_statuses avoiding N+1 connections (core/claims.py, store.py)
5. Conformance suite assertion hardening under ``python -O`` (foundry_exec/testing/)
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from foundry_exec import (
    AuditAction,
    AuditContext,
    AuditDecision,
    ClaimRecord,
    EngineState,
    EngineStatus,
    OrderVerdict,
    RiskLimits,
    Side,
    SimulatedBroker,
    SQLiteClaimStore,
    SubmitResult,
    SubmitStatus,
    Verdict,
)
from foundry_exec.core.claims import ClaimStore, ResultRecord
from tests.invariants.helpers import MON, TUE, Targets, at, world

ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ 1. R9 late-fill fee


def test_v012_1_late_fill_fee_inferred_cleanly_during_catch_up(tmp_path: Path) -> None:
    """Replicates R9: a fill missed on Monday with a bounded fee reconciles CLEAN on Tuesday."""

    # Happy path: $0.99 fee on ~$4,000 order (cap $20.00) clears cleanly on Tuesday.
    w = world(tmp_path / "within", Targets({"AAA": 0.04}), fee="0.99")
    w.broker.hold("AAA")
    assert w.engine.run_session().status == "traded"
    w.clock.set(at(MON, 15))
    w.broker.fill(w.broker.orders[0].order_id)
    w.broker.close_session(MON)

    w.clock.set(at(TUE))
    # Preflight predicts CLEAN + would record fee 0.99 without mutating state.
    events_before = len(w.state.events())
    pre = w.engine.preflight()
    assert pre.ok, pre.summary()
    recon_check = next(c for c in pre.checks if c.name == "reconcile")
    assert "would record fee 0.99" in recon_check.detail
    assert len(w.state.events()) == events_before

    # End-of-day (or pre-trade) reconcile clears CLEAN, stores fill & fee, settles Monday.
    assert w.engine.end_of_day() is Verdict.CLEAN
    assert w.engine.status().status is EngineStatus.ACTIVE
    assert w.state.settled_sessions() == {MON}
    ledger = w.state.ledger(w.claims)
    assert len(ledger.fills) == 1
    fees = [a for a in ledger.adjustments if a.kind == "fee"]
    assert len(fees) == 1
    assert fees[0].key.startswith("fee:")
    assert fees[0].amount == Decimal("0.99")

    # Repeated reconcile stays CLEAN without recording a second fee; a new drift suspends.
    w.clock.advance(timedelta(minutes=5))
    assert w.engine.reconcile() is Verdict.CLEAN
    assert len([a for a in w.state.ledger(w.claims).adjustments if a.kind == "fee"]) == 1
    w.broker.cash -= Decimal("1.00")
    w.clock.advance(timedelta(minutes=1))
    assert w.engine.reconcile() is Verdict.SUSPEND

    # Over-cap late fee ($25 > $20 cap) must still SUSPEND and record zero fees.
    w_over = world(tmp_path / "over", Targets({"AAA": 0.04}), fee="25.00")
    w_over.broker.hold("AAA")
    assert w_over.engine.run_session().status == "traded"
    w_over.clock.set(at(MON, 15))
    w_over.broker.fill(w_over.broker.orders[0].order_id)
    w_over.broker.close_session(MON)
    w_over.clock.set(at(TUE))
    assert w_over.engine.end_of_day() is Verdict.SUSPEND
    assert w_over.engine.status().status is EngineStatus.SUSPENDED
    assert [a for a in w_over.state.ledger(w_over.claims).adjustments if a.kind == "fee"] == []


# ------------------------------------------------------------------ 2. R10 auditor scope


def test_v012_2_auditor_chunk_receives_only_in_scope_positions_and_prices(
    tmp_path: Path,
) -> None:
    """Replicates R10: custom auditor callbacks see only their chunk's symbols."""

    seen: list[tuple[set[str], set[str], set[str], int]] = []

    def audit(ctx: AuditContext) -> AuditDecision:
        chunk_syms = {o.symbol for o in ctx.orders}
        seen.append((chunk_syms, set(ctx.positions), set(ctx.prices), ctx.held_outside_scope))
        return AuditDecision({o.intent_id: OrderVerdict(AuditAction.APPROVE) for o in ctx.orders})

    w = world(
        tmp_path,
        positions={"AAA": 1, "BBB": 1},
        max_review_items=1,
        auditor=audit,
    )
    report = w.engine.run_session(dry_run=True)
    assert report.status == "dry_run"
    assert len(seen) == 3

    for chunk_syms, pos_syms, price_syms, outside in seen:
        assert len(chunk_syms) == 1
        assert pos_syms <= chunk_syms
        assert price_syms == chunk_syms
        if chunk_syms == {"CCC"}:
            assert pos_syms == set()
            assert outside == 2
        else:
            assert pos_syms == chunk_syms
            assert outside == 1


# ------------------------------------------------------------------ 3. Per-session max_turnover


def test_v012_3_max_turnover_accumulates_across_invocations_in_same_session(
    tmp_path: Path,
) -> None:
    """Repeated run_session calls in one session accumulate turnover; rejected claims excluded."""

    strategy = Targets({"AAA": 0.04})
    w = world(
        tmp_path,
        strategy,
        limits=RiskLimits(max_turnover=0.06, max_gross=1.0, max_net=1.0),
    )

    # First invocation on Monday: buys ~4% AAA ($4,000) <= 6% turnover cap.
    first = w.engine.run_session()
    assert first.status == "traded"
    assert w.broker.positions.get("AAA", Decimal(0)) == Decimal(80)

    # Second invocation same session: adding 4% BBB ($3,960) pushes session turnover to ~8% > 6%.
    strategy.targets = {"AAA": 0.04, "BBB": 0.04}
    w.clock.advance(timedelta(minutes=5))
    second = w.engine.run_session()
    assert second.status == "no_orders"
    assert "turnover" in second.rejected.values()
    assert "BBB" not in w.broker.positions

    # Next session (Tuesday): Monday's turnover does not carry over, so BBB trades cleanly.
    w.broker.close_session(MON)
    w.clock.set(at(MON, 16, 30))
    assert w.engine.end_of_day() is Verdict.CLEAN
    w.clock.set(at(TUE))
    third = w.engine.run_session()
    assert third.status == "traded"
    assert w.broker.positions.get("BBB", Decimal(0)) > 0

    # Refused (REJECTED_BY_BROKER) claims must NOT consume session turnover budget.
    w_ref = world(
        tmp_path / "refused",
        Targets({"AAA": 0.04}),
        limits=RiskLimits(max_turnover=0.06, max_gross=1.0, max_net=1.0),
    )
    w_ref.broker.refuse(symbol="AAA")
    ref_first = w_ref.engine.run_session()
    assert ref_first.status == "traded"
    assert "AAA" not in w_ref.broker.positions
    w_ref.engine.strategy = Targets({"BBB": 0.04})
    w_ref.clock.advance(timedelta(minutes=5))
    ref_second = w_ref.engine.run_session()
    assert ref_second.status == "traded"
    assert w_ref.broker.positions.get("BBB", Decimal(0)) > 0


# ------------------------------------------------------------------ 4. Bulk latest_statuses


class _LegacyClaimStore:
    """Third-party ClaimStore implementing only the minimal protocol (no latest_statuses)."""

    def __init__(self, inner: SQLiteClaimStore) -> None:
        self._inner = inner
        self.latest_status_calls = 0

    def claim_if_absent(self, claim: ClaimRecord, session_cap: int | None = None) -> bool:
        return self._inner.claim_if_absent(claim, session_cap=session_cap)

    def append_result(
        self, intent_id: str, result: SubmitResult, at: datetime | None = None
    ) -> None:
        self._inner.append_result(intent_id, result, at)

    def get(self, intent_id: str) -> ClaimRecord | None:
        return self._inner.get(intent_id)

    def claims(self, session: date | None = None) -> list[ClaimRecord]:
        return self._inner.claims(session)

    def results(self, intent_id: str) -> list[ResultRecord]:
        return self._inner.results(intent_id)

    def latest_status(self, intent_id: str) -> SubmitStatus | None:
        self.latest_status_calls += 1
        return self._inner.latest_status(intent_id)


def test_v012_4_ledger_uses_bulk_latest_statuses_with_zero_n_plus_one_churn(
    tmp_path: Path,
) -> None:
    """EngineState.ledger() queries all statuses in one connection and matches legacy fallback."""

    now = at(MON)
    claims = SQLiteClaimStore(tmp_path / "claims.sqlite", clock=lambda: now)
    state = EngineState(tmp_path / "state.sqlite", clock=lambda: now)
    state.initialise(SimulatedBroker(clock=lambda: now).snapshot(MON))

    expected_rejected: set[str] = set()
    for i in range(25):
        iid = f"intent_{i:02d}"
        claims.claim_if_absent(
            ClaimRecord(iid, MON, "sim-paper", "AAA", Side.BUY, 1, Decimal("50"), now)
        )
        if i % 4 == 1:
            claims.append_result(iid, SubmitResult(SubmitStatus.SUBMITTED, f"ord-{i}"), now)
        elif i % 4 == 2:
            claims.append_result(iid, SubmitResult(SubmitStatus.UNCERTAIN, None, "timeout"), now)
            claims.append_result(
                iid, SubmitResult(SubmitStatus.REJECTED_BY_BROKER, None, "refused"), now
            )
            expected_rejected.add(iid)
        elif i % 4 == 3:
            claims.append_result(
                iid, SubmitResult(SubmitStatus.REJECTED_BY_BROKER, None, "no"), now
            )
            expected_rejected.add(iid)

    # Bulk lookup matches single-row latest_status on both full and filtered queries.
    all_bulk = claims.latest_statuses()
    assert len(all_bulk) == 25
    subset = claims.latest_statuses(["intent_00", "intent_01", "intent_02", "unclaimed"])
    assert set(subset) == {"intent_00", "intent_01", "intent_02"}
    for iid, status in all_bulk.items():
        assert claims.latest_status(iid) is status

    # EngineState.ledger() must not call latest_status() per claim and must use <= 2 connections.
    with (
        patch.object(claims, "latest_status", wraps=claims.latest_status) as single_spy,
        patch.object(claims, "_connect", wraps=claims._connect) as conn_spy,
    ):
        ledger_bulk = state.ledger(claims)
    assert single_spy.call_count == 0
    assert conn_spy.call_count == 2  # 1 for claims() + 1 for latest_statuses()
    assert ledger_bulk.rejected_intents == frozenset(expected_rejected)

    # Fallback for custom ClaimStore without latest_statuses returns identical LedgerState.
    legacy = _LegacyClaimStore(claims)
    assert isinstance(legacy, ClaimStore)
    ledger_legacy = state.ledger(legacy)
    assert legacy.latest_status_calls == 25
    assert ledger_bulk == ledger_legacy


# ------------------------------------------------------------------ 5. Conformance under python -O


def test_v012_5_conformance_suites_fail_loudly_under_python_optimize() -> None:
    """Conformance modules contain no bare assert statements and still fail under ``python -O``."""

    for rel in (
        "foundry_exec/testing/broker_conformance.py",
        "foundry_exec/testing/claimstore_conformance.py",
    ):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        asserts = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)]
        assert asserts == [], f"bare assert found in {rel} at lines {asserts}"

    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    probe = """
from foundry_exec.core.claims import SQLiteClaimStore
from foundry_exec.core.simulated import SimulatedBroker
from foundry_exec.testing.broker_conformance import run_broker_conformance
from foundry_exec.testing.claimstore_conformance import run_claimstore_conformance
from tests.conformance.broker_harnesses import SimulatedHarness
from tests.conformance.test_sqlite_claimstore import _ForgetfulStore

# 1. Valid backends pass under python -O.
run_claimstore_conformance(SQLiteClaimStore, processes=False)
run_broker_conformance(SimulatedHarness)

# 2. Broken claim store MUST fail loudly under python -O.
try:
    run_claimstore_conformance(_ForgetfulStore, processes=False)
except AssertionError as exc:
    assert_msg = str(exc)
    if "claim_if_absent_is_atomic" not in assert_msg:
        raise SystemExit(f"unexpected claimstore error: {assert_msg}")
else:
    raise SystemExit("broken claim store silently passed under python -O")

# 3. Broken broker harness MUST fail loudly under python -O.
class BrokenHarness(SimulatedHarness):
    def __init__(self):
        super().__init__()
        self.broker.account_id = ""

try:
    run_broker_conformance(BrokenHarness, only=["account_id_is_stable_and_non_empty"])
except AssertionError as exc:
    if "account_id" not in str(exc):
        raise SystemExit(f"unexpected broker error: {exc}")
else:
    raise SystemExit("broken broker silently passed under python -O")

print("OK_UNDER_PYTHON_O")
"""
    done = subprocess.run(
        [sys.executable, "-O", "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, f"stderr:\n{done.stderr}\nstdout:\n{done.stdout}"
    assert "OK_UNDER_PYTHON_O" in done.stdout

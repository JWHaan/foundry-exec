from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from foundry_exec.core.claims import ClaimRecord, SQLiteClaimStore
from foundry_exec.core.recon import CashAdjustment, Fill, LedgerConflictError
from foundry_exec.core.store import EngineState, EngineStatus, StateError
from foundry_exec.core.types import BrokerSnapshot, Position, Side, SubmitResult, SubmitStatus

NOW = datetime(2026, 12, 7, 15, tzinfo=UTC)
SNAP = BrokerSnapshot("acc", date(2026, 12, 7), NOW, "1000.50", (Position("AAA", 3, "50"),))


def state(tmp_path: Path) -> EngineState:
    s = EngineState(tmp_path / "state.sqlite", clock=lambda: NOW)
    s.initialise(SNAP)
    return s


def test_initialise_once_and_rebuild_ledger(tmp_path: Path) -> None:
    s = state(tmp_path)
    with pytest.raises(StateError):
        s.initialise(SNAP)
    claims = SQLiteClaimStore(tmp_path / "claims.sqlite")
    claims.claim_if_absent(
        ClaimRecord("i1", date(2026, 12, 7), "acc", "AAA", Side.BUY, 1, Decimal(50), NOW)
    )
    claims.append_result("i1", SubmitResult(SubmitStatus.REJECTED_BY_BROKER), NOW)
    ledger = s.ledger(claims)
    assert ledger.account_id == "acc" and ledger.baseline_cash == Decimal("1000.50")
    assert ledger.baseline_positions == (Position("AAA", 3, 50),)
    assert ledger.rejected_intents == frozenset({"i1"})


def test_uninitialised_state_refuses(tmp_path: Path) -> None:
    s = EngineState(tmp_path / "s.sqlite")
    assert not s.initialised()
    with pytest.raises(StateError):
        s.account_id()
    with pytest.raises(StateError):
        s.halt_state()


def test_fills_only_grow(tmp_path: Path) -> None:
    s = state(tmp_path)
    claims = SQLiteClaimStore(tmp_path / "claims.sqlite")
    s.commit_fills([Fill("B1", "i1", 2, Decimal("100.10"), NOW)])
    s.commit_fills([Fill("B1", "i1", 1, Decimal("50.05"), NOW)])
    (fill,) = s.ledger(claims).fills
    assert fill.quantity == 2 and fill.notional == Decimal("100.10")


def test_adjustments_are_keyed_and_append_only(tmp_path: Path) -> None:
    s = state(tmp_path)
    item = CashAdjustment("financing", "financing:2026-12-07", Decimal("1.25"), NOW)
    s.record_adjustment(item)
    s.record_adjustment(item)  # same amount: no-op
    with pytest.raises(LedgerConflictError):
        s.record_adjustment(CashAdjustment("financing", item.key, Decimal("2"), NOW))
    manual = s.record_manual_adjustment("3.50", by="owner", reason="bank fee")
    assert manual.kind == "manual"
    with pytest.raises(ValueError):
        s.record_manual_adjustment(1, by="", reason="x")
    claims = SQLiteClaimStore(tmp_path / "claims.sqlite")
    assert [a.amount for a in s.ledger(claims).adjustments] == [Decimal("1.25"), Decimal("3.50")]


def test_halts_are_sticky_and_only_humans_resume(tmp_path: Path) -> None:
    s = state(tmp_path)
    assert s.halt_state().status is EngineStatus.ACTIVE
    s.halt(EngineStatus.KILLED, "unclaimed order")
    s.halt(EngineStatus.SUSPENDED, "automation tries to soften a kill")
    assert s.halt_state().status is EngineStatus.KILLED
    with pytest.raises(ValueError):
        s.halt(EngineStatus.ACTIVE, "automation tries to resume")
    with pytest.raises(ValueError):
        s.halt(EngineStatus.SUSPENDED, "spoof", actor="human:owner")
    with pytest.raises(ValueError):
        s.resume(by=" ", reason="x")
    with pytest.raises(ValueError):
        s.resume(by="owner", reason="")
    # The halt persists across a new process (a fresh handle on the same file).
    again = EngineState(tmp_path / "state.sqlite")
    assert again.halt_state().status is EngineStatus.KILLED
    again.resume(by="owner", reason="cancelled the stray order")
    halt = s.halt_state()
    assert halt.status is EngineStatus.ACTIVE and halt.actor == "human:owner"


def test_database_refuses_automation_resume_and_log_edits(tmp_path: Path) -> None:
    s = state(tmp_path)
    s.halt(EngineStatus.KILLED, "x")
    s.record_adjustment(CashAdjustment("fee", "fee:x", Decimal(1), NOW))
    with sqlite3.connect(tmp_path / "state.sqlite") as db:
        for sql in (
            "UPDATE halt SET status = 'ACTIVE', actor = 'engine'",
            "UPDATE halt SET status = 'SUSPENDED'",
            "DELETE FROM halt",
            "DELETE FROM events",
            "UPDATE events SET kind = 'x'",
            "DELETE FROM adjustments",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)


def test_event_log(tmp_path: Path) -> None:
    s = state(tmp_path)
    s.event("custom", {"amount": Decimal("1.5"), "when": NOW, "tags": {"b", "a"}})
    events = s.events()
    assert [e.kind for e in events] == ["initialised", "custom"]
    assert events[-1].detail == {"amount": "1.5", "when": NOW.isoformat(), "tags": ["a", "b"]}
    assert [e.kind for e in s.events(1)] == ["custom"]
    assert s.events(since_seq=events[-1].seq) == []


def test_run_lock_is_exclusive_across_processes(tmp_path: Path) -> None:
    """The operating system lock holds between processes, and is freed when its holder
    exits (no stale lease after a crash)."""

    import subprocess
    import sys
    import textwrap

    state = EngineState(tmp_path / "state.sqlite")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(f"""
                import sys
                from foundry_exec.core.store import EngineState
                state = EngineState({str(tmp_path / "state.sqlite")!r})
                with state.run_lock() as held:
                    print("held" if held else "busy", flush=True)
                    sys.stdin.readline()
            """),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        with state.run_lock() as held:
            assert not held
    finally:
        holder.communicate("done\n", timeout=30)
    with state.run_lock() as held:
        assert held
        with state.run_lock() as nested:  # a second holder in the same process
            assert not nested

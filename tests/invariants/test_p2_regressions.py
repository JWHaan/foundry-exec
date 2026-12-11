"""Targeted regression tests for the three P2 findings (v0.1.1):

- Finding 8: CLI ergonomics & failure visibility on preflight, check, and --dry-run
- Finding 9: Exact Decimal precision in SQLite storage upserts (no REAL casts)
- Finding 10: BEGIN IMMEDIATE transaction boundaries & concurrency in commit_fills/state writes
"""

from __future__ import annotations

import json
import sqlite3
import textwrap
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from foundry_exec import (
    EngineState,
    EngineStatus,
    SimulatedBroker,
    cli,
)
from foundry_exec.cli import EXIT_DEGRADED, EXIT_ERROR, EXIT_HALTED, EXIT_OK
from foundry_exec.config import STARTER_CONFIG, STARTER_STRATEGY, load_config
from foundry_exec.core.claims import SQLiteClaimStore
from foundry_exec.core.recon import Fill
from foundry_exec.core.types import BrokerSnapshot, Position
from tests.invariants.helpers import MON, at

# ------------------------------------------------------------------ Finding 8


def test_p2_8_check_and_preflight_surface_missing_state_strategy_and_breaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """check and preflight must never return exit 0 on unready/broken setups."""

    # Missing state: check exits DEGRADED (not OK).
    cfg_uninit = tmp_path / "uninit.toml"
    cfg_uninit.write_text(STARTER_CONFIG, encoding="utf-8")
    (tmp_path / "my_strategy.py").write_text(STARTER_STRATEGY, encoding="utf-8")
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        assert cli.main(["check", "--config", str(cfg_uninit)]) == EXIT_DEGRADED
        assert "not initialised" in capsys.readouterr().out

    # Initialised state with no strategy: preflight reports [FAIL] strategy + action, exits 4.
    cfg_nostrat = tmp_path / "nostrat.toml"
    cfg_nostrat.write_text('state = "nostrat-state"\n[broker]\nkind = "simulated"\n')
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        assert cli.main(["init", "--config", str(cfg_nostrat)]) == EXIT_OK
        capsys.readouterr()
        assert cli.main(["preflight", "--config", str(cfg_nostrat)]) == EXIT_DEGRADED
        out = capsys.readouterr().out
        assert "[FAIL] strategy:" in out
        assert "action:" in out

    # Account mismatch: check exits EXIT_ERROR (1), preflight exits EXIT_ERROR (1).
    cfg_mismatch = tmp_path / "mismatch.toml"
    cfg_mismatch.write_text(
        'state = "nostrat-state"\nstrategy = "my_strategy.py:MyStrategy"\n'
        '[broker]\nkind = "simulated"\n[broker.simulated]\naccount_id = "other-acct"\n'
    )
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        # Remove simulated_broker.json so load_simulated creates fresh "other-acct"
        sim_file = tmp_path / "nostrat-state" / "simulated_broker.json"
        sim_file.unlink()
        assert cli.main(["check", "--config", str(cfg_mismatch)]) == EXIT_ERROR
        assert "belongs to account" in capsys.readouterr().err
        assert cli.main(["preflight", "--config", str(cfg_mismatch)]) == EXIT_ERROR
        out = capsys.readouterr().out
        assert "[FAIL] account:" in out and "action:" in out


def test_p2_8_preflight_and_dry_run_report_actionable_diagnostics(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """preflight and run --dry-run surface break details, market hours, risk rejections,
    and cleanly separate clean idle (0) vs degraded (4) vs halted (3)."""

    cfg = tmp_path / "engine.toml"
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        assert cli.main(["init", "--config", str(cfg)]) == EXIT_OK
        capsys.readouterr()

    # 1. Pre-open (08:00 ET): preflight notes pre-open; dry-run flags outside market hours -> 4.
    with patch.object(cli, "command_clock", return_value=lambda: at(MON, 8)):
        assert cli.main(["preflight", "--config", str(cfg)]) == EXIT_OK
        assert "pre-open" in capsys.readouterr().out
        assert cli.main(["run", "--dry-run", "--config", str(cfg)]) == EXIT_DEGRADED
        out = capsys.readouterr().out
        assert "outside regular trading hours" in out
        assert "DEGRADED" in out

    # 2. Unacknowledged cash break: preflight prints cash_mismatch detail + action; dry-run -> 4.
    config = load_config(cfg)
    sim_file = config.state / "simulated_broker.json"
    saved = sim_file.read_text(encoding="utf-8")
    broken = json.loads(saved)
    broken["cash"] = "98000"
    sim_file.write_text(json.dumps(broken), encoding="utf-8")
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        assert cli.main(["preflight", "--config", str(cfg)]) == EXIT_DEGRADED
        out = capsys.readouterr().out
        assert "cash_mismatch" in out
        assert "action:" in out
        assert cli.main(["run", "--dry-run", "--config", str(cfg)]) == EXIT_DEGRADED
        dry_out = capsys.readouterr().out
        assert "cash_mismatch" in dry_out
        assert "DEGRADED" in dry_out
    sim_file.write_text(saved, encoding="utf-8")

    # 3. Risk rejection of all planned orders in dry-run -> explicit symbol + reason + exit 4.
    (tmp_path / "my_strategy.py").write_text(
        textwrap.dedent("""
        class MyStrategy:
            name = "overweight"
            universe = ("AAPL",)
            def target_weights(self, ctx):
                return {"AAPL": 0.08}  # $8,000 <= $10k notional cap, > 5% max_position_weight
        """),
        encoding="utf-8",
    )
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        assert cli.main(["run", "--dry-run", "--config", str(cfg)]) == EXIT_DEGRADED
        out = capsys.readouterr().out
        assert "AAPL: position_weight" in out
        assert "DEGRADED" in out

    # 4. Clean idle strategy in dry-run -> exit 0 with no DEGRADED/HALTED marker.
    (tmp_path / "my_strategy.py").write_text(
        textwrap.dedent("""
        class MyStrategy:
            name = "idle"
            universe = ("AAPL",)
            def target_weights(self, ctx):
                return {}
        """),
        encoding="utf-8",
    )
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        assert cli.main(["run", "--dry-run", "--config", str(cfg)]) == EXIT_OK
        out = capsys.readouterr().out
        assert "nothing to trade" in out
        assert "DEGRADED" not in out and "HALTED" not in out

    # 5. Halted engine: dry-run and preflight both print HALTED guidance and exit 3.
    state = EngineState(config.state / "state.sqlite", clock=lambda: at(MON))
    state.halt(EngineStatus.SUSPENDED, "manual audit pause")
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        assert cli.main(["preflight", "--config", str(cfg)]) == EXIT_HALTED
        pre_out = capsys.readouterr().out
        assert "manual audit pause" in pre_out and "resume" in pre_out
        assert cli.main(["run", "--dry-run", "--config", str(cfg)]) == EXIT_HALTED
        dry_halt = capsys.readouterr().out
        assert "HALTED" in dry_halt and "resume" in dry_halt


# ------------------------------------------------------------------ Finding 9


def test_p2_9_commit_fills_uses_exact_decimal_without_real_cast_precision_loss(
    tmp_path: Path,
) -> None:
    """Quantities that collapse in IEEE 754 float64 must compare and round-trip exactly."""

    # Confirm zero CAST(... AS REAL) in storage modules.
    store_src = (
        Path(__file__).resolve().parents[2] / "foundry_exec" / "core" / "store.py"
    ).read_text(encoding="utf-8")
    claims_src = (
        Path(__file__).resolve().parents[2] / "foundry_exec" / "core" / "claims.py"
    ).read_text(encoding="utf-8")
    assert "AS REAL" not in store_src
    assert "AS REAL" not in claims_src

    now = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    cash_exact = Decimal("9999999999999999.123456789012345")
    pos_qty = Decimal("10000000000000000.01")
    pos_price = Decimal("123.4567890123456789")
    state = EngineState(tmp_path / "state.sqlite", clock=lambda: now)
    state.initialise(
        BrokerSnapshot("acc", MON, now, cash_exact, (Position("AAA", pos_qty, pos_price),))
    )
    claims = SQLiteClaimStore(tmp_path / "claims.sqlite", clock=lambda: now)

    # These two Decimals are indistinguishable as IEEE 754 float64!
    q_small = Decimal("10000000000000000.01")
    q_large = Decimal("10000000000000000.02")
    assert float(q_small) == float(q_large)

    notional_small = Decimal("500000000000000000.111111111")
    notional_large = Decimal("500000000000000000.222222222")

    # Initial insert, then monotone growth to q_large (must update!).
    state.commit_fills([Fill("ORD-1", "intent-1", q_small, notional_small, now)])
    state.commit_fills([Fill("ORD-1", "intent-1", q_large, notional_large, now)])
    (stored,) = state.ledger(claims).fills
    assert stored.quantity == q_large
    assert stored.notional == notional_large

    # Regression attempt back to q_small (must NOT overwrite q_large!).
    state.commit_fills([Fill("ORD-1", "intent-1", q_small, notional_small, now)])
    (after_regress,) = state.ledger(claims).fills
    assert after_regress.quantity == q_large
    assert after_regress.notional == notional_large

    # Baseline cash and positions round-trip with full Decimal precision.
    ledger = state.ledger(claims)
    assert ledger.baseline_cash == cash_exact
    assert ledger.baseline_positions == (Position("AAA", pos_qty, pos_price),)


# ------------------------------------------------------------------ Finding 10


def test_p2_10_commit_fills_is_atomic_and_concurrent_state_writes_never_deadlock(
    tmp_path: Path,
) -> None:
    """commit_fills rolls back atomically on failure, and concurrent readers/writers
    never raise SQLITE_BUSY or drop updates under BEGIN IMMEDIATE."""

    now = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    db_path = tmp_path / "state.sqlite"
    state = EngineState(db_path, clock=lambda: now)
    state.initialise(SimulatedBroker(clock=lambda: at(MON)).snapshot(MON))
    claims = SQLiteClaimStore(tmp_path / "claims.sqlite", clock=lambda: now)

    # Atomicity: a failure on the 2nd fill in a batch rolls back the 1st fill too.
    good_fill = Fill("ORD-GOOD", "intent-good", Decimal("10"), Decimal("500"), now)

    class _ExplodingFill:
        order_id = "ORD-BAD"
        intent_id = "intent-bad"
        quantity = Decimal("5")
        notional = Decimal("250")

        @property
        def observed_at(self) -> datetime:
            raise RuntimeError("simulated mid-batch crash")

    with pytest.raises(RuntimeError, match="simulated mid-batch crash"):
        state.commit_fills([good_fill, _ExplodingFill()])  # type: ignore[list-item]
    assert state.ledger(claims).fills == ()

    # Concurrency: simultaneous commit_fills, manual adjustments, halts, and readers.
    errors: list[BaseException] = []
    barrier = threading.Barrier(10)

    def fill_writer(idx: int) -> None:
        try:
            s = EngineState(db_path, clock=lambda: now)
            barrier.wait(30)
            for step in range(1, 6):
                s.commit_fills(
                    [
                        Fill(
                            f"ORD-{idx}",
                            f"intent-{idx}",
                            Decimal(step),
                            Decimal(step * 50),
                            now,
                        )
                    ]
                )
        except BaseException as exc:
            errors.append(exc)

    def adjustment_writer(idx: int) -> None:
        try:
            s = EngineState(db_path, clock=lambda: now)
            barrier.wait(30)
            s.record_manual_adjustment(Decimal("1.25"), by=f"op-{idx}", reason="concurrent test")
        except BaseException as exc:
            errors.append(exc)

    def reader() -> None:
        try:
            ro = EngineState(db_path, read_only=True)
            barrier.wait(30)
            for _ in range(15):
                ro.halt_state()
                ro.events(10)
        except BaseException as exc:
            errors.append(exc)

    threads = [
        *[threading.Thread(target=fill_writer, args=(i,)) for i in range(4)],
        *[threading.Thread(target=adjustment_writer, args=(i,)) for i in range(4)],
        *[threading.Thread(target=reader) for _ in range(2)],
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == [], f"concurrent SQLite operations raised: {errors!r}"
    ledger = state.ledger(claims)
    assert {f.order_id: f.quantity for f in ledger.fills} == {
        f"ORD-{i}": Decimal("5") for i in range(4)
    }
    manual_keys = sorted(a.key for a in ledger.adjustments if a.kind == "manual")
    assert manual_keys == ["manual:1", "manual:2", "manual:3", "manual:4"]

    # Verify WAL mode is active on the state database.
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

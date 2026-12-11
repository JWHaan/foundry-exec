"""Targeted regression tests for the seven P1 findings from docs/APPLICATION_REVIEW.md.

Each test replicates the corresponding scenario in ``docs/review_replay.py`` and
verifies fail-closed behaviour across edge cases without external dependencies.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from foundry_exec import (
    ClaimStorageError,
    EngineState,
    EngineStatus,
    JudgeDecision,
    OrderGate,
    RiskLimits,
    SimulatedBroker,
    StateError,
    cli,
    us_equities,
)
from foundry_exec.adapters.alpaca import AlpacaPaperBroker
from foundry_exec.cli import EXIT_DEGRADED, EXIT_ERROR, EXIT_HALTED, EXIT_OK
from foundry_exec.config import load_config, load_simulated, save_simulated
from foundry_exec.core.claims import ClaimRecord, SQLiteClaimStore
from foundry_exec.core.types import Intent, PricedOrder, Side, SubmitResult, SubmitStatus
from tests.fakes.fake_alpaca import FakeAlpaca
from tests.invariants.helpers import MON, TUE, Targets, at, world

# ------------------------------------------------------------------ Finding 1


def test_p1_1_failed_exit_cannot_breach_gross_exposure_cap(tmp_path: Path) -> None:
    """Replicates R1: a refused exit must never finance a dependent entry."""

    w = world(
        tmp_path,
        Targets({"BBB": 0.04}),
        cash=96_000,
        positions={"AAA": 80},
        limits=RiskLimits(max_gross=0.05, max_net=0.05),
    )
    w.broker.refuse(symbol="AAA")
    report = w.engine.run_session()

    gross = sum((abs(q) * w.broker.prices[s] for s, q in w.broker.positions.items()), Decimal(0))
    assert report.book_value == Decimal("100000")
    assert gross / report.book_value <= Decimal("0.05")
    assert "BBB" not in w.broker.positions
    assert "gross_exposure" in report.rejected.values()
    assert len(w.claims.claims(MON)) == 1
    assert w.claims.claims(MON)[0].symbol == "AAA"


def test_p1_1_pessimistic_risk_blocks_net_and_buying_power_and_admits_after_fill(
    tmp_path: Path,
) -> None:
    """Unconfirmed exits never grant net capacity or buying power; confirmed fills do."""

    # Tight net cap (5%) with wider gross cap (10%): unconfirmed sell of AAA (+4%)
    # must not offset a new BBB (+4%) buy.
    w_net = world(
        tmp_path / "net",
        Targets({"BBB": 0.04}),
        cash=96_000,
        positions={"AAA": 80},
        limits=RiskLimits(max_gross=0.10, max_net=0.05),
    )
    w_net.broker.refuse(symbol="AAA")
    report = w_net.engine.run_session()
    assert "BBB" not in w_net.broker.positions
    assert "net_exposure" in report.rejected.values()

    # Once the exit actually fills, the subsequent session sees confirmed capacity and enters BBB.
    w_rot = world(
        tmp_path / "rotate",
        Targets({"BBB": 0.04}),
        cash=96_000,
        positions={"AAA": 80},
        limits=RiskLimits(max_gross=0.05, max_net=0.05),
    )
    first = w_rot.engine.run_session()
    assert first.status == "traded"
    assert w_rot.broker.positions.get("AAA", Decimal(0)) == 0
    assert "BBB" not in w_rot.broker.positions  # deferred until exit is confirmed
    w_rot.clock.advance(timedelta(minutes=1))
    second = w_rot.engine.run_session()
    assert second.status == "traded"
    assert w_rot.broker.positions.get("BBB", Decimal(0)) > 0
    gross = sum(
        (abs(q) * w_rot.broker.prices[s] for s, q in w_rot.broker.positions.items()), Decimal(0)
    )
    assert gross / Decimal("100000") <= Decimal("0.05")

    # Confirmed cash / buying power: selling AAA ($4,000) with only $1,000 cash cannot
    # fund a $3,000 BBB purchase in the same unconfirmed batch.
    w_cash = world(
        tmp_path / "cash",
        Targets({"BBB": 0.40}),
        cash=1_000,
        positions={"AAA": 80},
        prices={"AAA": 50, "BBB": 100},
        limits=RiskLimits(
            max_position_weight=0.40,
            max_gross=1.0,
            max_net=1.0,
            max_turnover=2.0,
        ),
    )
    w_cash.broker.refuse(symbol="AAA")
    cash_report = w_cash.engine.run_session()
    assert "BBB" not in w_cash.broker.positions
    assert set(cash_report.rejected.values()) & {"gross_exposure", "buying_power"}


# ------------------------------------------------------------------ Finding 2


def test_p1_2_overlapping_reconcile_and_stale_save_cannot_clobber_simulator(
    tmp_path: Path,
) -> None:
    """Replicates R2: reconcile never overwrites simulated history, and stale saves refuse."""

    config_path = tmp_path / "engine.toml"
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        assert cli.main(["init", "--config", str(config_path)]) == EXIT_OK
        config = load_config(config_path)
        account_file = config.state / "simulated_broker.json"

        # Load a stale snapshot before a live run mutates simulated_broker.json.
        stale_unchanged = load_simulated(config, lambda: at(MON))
        stale_mutated = load_simulated(config, lambda: at(MON))

        # Run places 3 orders and persists them atomically.
        assert cli.main(["run", "--config", str(config_path)]) == EXIT_OK
        persisted = json.loads(account_file.read_text(encoding="utf-8"))
        assert len(persisted["orders"]) == 3

        # Reconcile is read-only and never overwrites simulated_broker.json.
        assert cli.main(["reconcile", "--config", str(config_path)]) == EXIT_OK
        assert len(json.loads(account_file.read_text(encoding="utf-8"))["orders"]) == 3

        # Saving an unchanged stale broker is a no-op and preserves the 3 orders.
        save_simulated(config, stale_unchanged)
        assert len(json.loads(account_file.read_text(encoding="utf-8"))["orders"]) == 3

        # Saving a concurrently mutated stale broker fails closed instead of clobbering.
        stale_mutated.rogue_order("AAPL", 1)
        with pytest.raises(StateError, match="changed concurrently"):
            save_simulated(config, stale_mutated)
        assert len(json.loads(account_file.read_text(encoding="utf-8"))["orders"]) == 3

        # Next reconcile stays clean.
        assert cli.main(["reconcile", "--config", str(config_path)]) == EXIT_OK


# ------------------------------------------------------------------ Finding 3


def test_p1_3_historical_order_mismatch_persists_and_blocks_preflight_and_trading(
    tmp_path: Path,
) -> None:
    """Replicates R3: an order_orphan during catch-up fails preflight and suspends trading."""

    strategy = Targets({"AAA": 0.04})
    w = world(tmp_path, strategy)
    w.broker.hold("AAA")
    assert w.engine.run_session().status == "traded"
    w.broker.reject(w.broker.orders[0].order_id)

    w.clock.set(at(TUE))
    strategy.targets = {"BBB": 0.04}
    orig_snapshot = w.broker.snapshot

    def corrupted_history(day: object) -> object:
        snap = orig_snapshot(day)  # type: ignore[arg-type]
        if day == MON:
            order = snap.orders[0]
            return replace(snap, orders=(replace(order, qty=order.qty + 1),))
        return snap

    with patch.object(w.broker, "snapshot", side_effect=corrupted_history):
        # Preflight must fail its reconcile check without writing anything.
        events_before = len(w.state.events())
        preflight = w.engine.preflight()
        assert not preflight.ok
        recon_check = next(c for c in preflight.checks if c.name == "reconcile")
        assert not recon_check.ok
        assert MON.isoformat() in recon_check.detail
        assert len(w.state.events()) == events_before

        # Dry run must also refuse to plan/trade.
        dry = w.engine.run_session(dry_run=True)
        assert dry.status == "no_orders" and "suspend" in dry.reason

        # Live session must halt durably to SUSPENDED and send zero orders.
        report = w.engine.run_session()
        assert report.status == "halted"
        assert report.guard == ["pre-trade suspend"]
        assert w.engine.status().status is EngineStatus.SUSPENDED
        assert MON not in w.state.settled_sessions()
        assert "BBB" not in w.broker.positions

        # Across a restart, the halt persists and preflight continues to fail.
        restarted = w.restart()
        assert restarted.status().status is EngineStatus.SUSPENDED
        assert not restarted.preflight().ok
        assert restarted.run_session().status == "halted"


# ------------------------------------------------------------------ Finding 4


def test_p1_4_regular_hours_enforced_atomically_at_execution_gate(tmp_path: Path) -> None:
    """Replicates R4: pre-open (08:00 ET) and post-close TOCTOU (15:59 -> 16:01 ET) abort."""

    # Case A: 08:00 ET (before 09:30 open) — must claim and send nothing, exit non-zero.
    w_early = world(tmp_path / "early", start=at(MON, 8))
    early_report = w_early.engine.run_session()
    assert early_report.status != "traded"
    assert early_report.reason == "outside regular trading hours"
    assert w_early.broker.place_calls == []
    assert w_early.claims.claims() == []
    assert cli.session_exit_code(early_report, w_early.state) == EXIT_DEGRADED

    # Case B: starts at 15:59 ET, judge pushes clock to 16:01 ET — TOCTOU aborted before claim/send.
    w_late = world(tmp_path / "late", start=at(MON, 15, 59))

    def slow_judge(_ctx: object) -> JudgeDecision:
        w_late.clock.advance(timedelta(minutes=2))
        return JudgeDecision()

    w_late.engine.judge = slow_judge
    late_report = w_late.engine.run_session()
    assert late_report.status != "traded"
    assert late_report.reason == "outside regular trading hours"
    assert w_late.broker.place_calls == []
    assert w_late.claims.claims() == []
    assert cli.session_exit_code(late_report, w_late.state) == EXIT_DEGRADED

    # Case C: mid-batch crossing 16:00 ET stops remaining orders immediately and exits non-zero.
    w_mid = world(tmp_path / "mid", start=at(MON, 15, 59, 59))
    real_place = w_mid.broker.place

    def place_across_close(order: PricedOrder) -> SubmitResult:
        res = real_place(order)
        w_mid.clock.set(at(MON, 16, 0, 0))
        return res

    w_mid.broker.place = place_across_close  # type: ignore[method-assign]
    mid_report = w_mid.engine.run_session()
    assert len(w_mid.broker.place_calls) == 1
    assert len(w_mid.claims.claims()) == 1
    assert any(o.reason == "outside regular trading hours" for o in mid_report.outcomes.values())
    assert cli.session_exit_code(mid_report, w_mid.state) == EXIT_DEGRADED

    # Case D: early close (13:00 ET) enforced directly by OrderGate.execute.
    early_cal = us_equities(early_closes={MON: time(13, 0)})
    gate = OrderGate(
        RiskLimits(),
        SQLiteClaimStore(tmp_path / "early_cal.sqlite"),
        "acc",
        clock=lambda: at(MON, 13, 0),
        calendar=early_cal,
    )
    order = PricedOrder(
        Intent("intent_ec", MON, "AAA", Side.BUY, 10, Decimal(50)), Decimal("50.10")
    )
    calls: list[PricedOrder] = []

    def record_place(o: PricedOrder) -> SubmitResult:
        calls.append(o)
        return SubmitResult(SubmitStatus.SUBMITTED, "1")

    outcomes = gate.execute([order], record_place)
    assert calls == []
    assert not outcomes["intent_ec"].sent
    assert outcomes["intent_ec"].reason == "outside regular trading hours"


# ------------------------------------------------------------------ Finding 5


@pytest.mark.parametrize(
    ("raw_ts", "expected_micros"),
    [
        ("2026-12-07T15:00:00Z", 0),
        ("2026-12-07T15:00:00.123Z", 123_000),
        ("2026-12-07T15:00:00.123456Z", 123_456),
        ("2026-12-07T15:00:00.123456789Z", 123_456),
        ("2026-12-07T10:00:00.123456-05:00", 123_456),
        ("2026-12-07T15:00:00.123456+00:00", 123_456),
    ],
)
def test_p1_5_alpaca_parses_fractional_second_and_nanosecond_timestamps(
    raw_ts: str, expected_micros: int
) -> None:
    """Replicates R5: fractional-second and nanosecond ISO timestamps are preserved."""

    clock = lambda: at(MON).replace(microsecond=123_456)  # noqa: E731
    fake = FakeAlpaca(clock)
    broker = AlpacaPaperBroker("key", "secret", transport=fake, clock=clock)

    # First check direct FakeAlpaca fractional clock (R5 exact reproduction).
    direct = broker.quotes(["AAA"])
    assert sorted(direct) == ["AAA"]
    assert direct["AAA"].at.microsecond == 123_456
    assert direct["AAA"].at.tzinfo is not None

    # Next check explicit timestamp variants including nanoseconds and numeric offsets.
    orig_transport = fake.__call__

    def custom_ts(method: str, url: str, headers: object, body: bytes | None) -> tuple[int, object]:
        status, data = orig_transport(method, url, headers, body)  # type: ignore[arg-type]
        if "/v2/stocks/quotes/latest" in url and isinstance(data, dict):
            data["quotes"]["AAA"]["t"] = raw_ts
        return status, data

    broker2 = AlpacaPaperBroker("key", "secret", transport=custom_ts, clock=clock)
    parsed = broker2.quotes(["AAA"])
    assert "AAA" in parsed
    assert parsed["AAA"].at.microsecond == expected_micros
    assert parsed["AAA"].at.tzinfo is not None
    assert parsed["AAA"].at.astimezone(UTC) == datetime(
        2026, 12, 7, 15, 0, 0, expected_micros, tzinfo=UTC
    )


def test_p1_5_alpaca_omits_naive_or_non_string_timestamps() -> None:
    clock = lambda: at(MON)  # noqa: E731
    fake = FakeAlpaca(clock)
    orig = fake.__call__

    for bad_ts in ("2026-12-07T15:00:00.123456", None, 12345):

        def bad_transport(
            method: str,
            url: str,
            headers: object,
            body: bytes | None,
            ts: object = bad_ts,
        ) -> tuple[int, object]:
            status, data = orig(method, url, headers, body)  # type: ignore[arg-type]
            if "/v2/stocks/quotes/latest" in url and isinstance(data, dict):
                data["quotes"]["AAA"]["t"] = ts
            return status, data

        broker = AlpacaPaperBroker("key", "secret", transport=bad_transport, clock=clock)
        assert "AAA" not in broker.quotes(["AAA"])


# ------------------------------------------------------------------ Finding 6


def test_p1_6_status_is_strictly_read_only_and_never_creates_claims_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Replicates R6: status never creates missing files/dirs and opens SQLite with mode=ro."""

    # Partial state: state.sqlite exists, claims.sqlite does NOT exist.
    partial = tmp_path / "partial"
    state = EngineState(partial / "state.sqlite", clock=lambda: at(MON))
    state.initialise(SimulatedBroker(clock=lambda: at(MON)).snapshot(MON))
    claims_file = partial / "claims.sqlite"
    assert not claims_file.exists()

    code = cli.main(["status", "--state", str(partial)])
    assert code == EXIT_ERROR
    assert not claims_file.exists()
    assert "claims.sqlite" in capsys.readouterr().err

    # Non-existent state directory: fails loudly and creates nothing.
    missing = tmp_path / "does-not-exist"
    assert cli.main(["status", "--state", str(missing)]) == EXIT_ERROR
    assert not missing.exists()
    capsys.readouterr()

    # Read-only EngineState refuses writes and missing files.
    with pytest.raises(StateError):
        EngineState(missing / "state.sqlite", read_only=True)
    assert not missing.exists()
    ro = EngineState(partial / "state.sqlite", read_only=True)
    assert ro.halt_state().status is EngineStatus.ACTIVE
    with pytest.raises(StateError, match="read-only"):
        ro.halt(EngineStatus.SUSPENDED, "must not write")

    # Complete state in a read-only directory succeeds via mode=ro without mutating files.
    complete = tmp_path / "complete"
    SQLiteClaimStore(complete / "claims.sqlite", clock=lambda: at(MON))
    complete_state = EngineState(complete / "state.sqlite", clock=lambda: at(MON))
    complete_state.initialise(SimulatedBroker(clock=lambda: at(MON)).snapshot(MON))
    before_files = sorted(p.name for p in complete.iterdir())
    os.chmod(complete, stat.S_IRUSR | stat.S_IXUSR)
    try:
        assert cli.main(["status", "--state", str(complete)]) == EXIT_OK
        assert "status ACTIVE" in capsys.readouterr().out
        assert sorted(p.name for p in complete.iterdir()) == before_files
    finally:
        os.chmod(complete, stat.S_IRWXU)


# ------------------------------------------------------------------ Finding 7


def test_p1_7_claim_write_failure_is_fatal_and_stale_quotes_are_not_exit_zero(
    tmp_path: Path,
) -> None:
    """Replicates R7: claim write failures halt to FAILED (exit 1); stale targets exit 4."""

    # Part A: stale quote on the only unheld target must not be reported as benign idle / exit 0.
    w_quotes = world(tmp_path / "quotes", Targets({"AAA": 0.04}))
    w_quotes.broker.stale_quotes("AAA", timedelta(minutes=30))
    quote_report = w_quotes.engine.run_session()
    assert quote_report.status == "no_orders"
    assert quote_report.reason != "nothing to trade"
    assert "AAA" in quote_report.reason
    assert cli.session_exit_code(quote_report, w_quotes.state) == EXIT_DEGRADED

    # Part B: claim_if_absent raising OSError halts session to FAILED and exits non-zero.
    w_claims = world(tmp_path / "claims")
    with patch.object(w_claims.claims, "claim_if_absent", side_effect=OSError("disk full")):
        fail_report = w_claims.engine.run_session()
    assert fail_report.status == "failed"
    assert w_claims.broker.place_calls == []
    assert w_claims.engine.status().status is EngineStatus.FAILED
    assert "claim_storage_error" in w_claims.kinds()
    assert cli.session_exit_code(fail_report, w_claims.state) == EXIT_ERROR
    # Subsequent run stays halted until a human resumes.
    next_report = w_claims.engine.run_session()
    assert next_report.status == "halted"
    assert cli.session_exit_code(next_report, w_claims.state) == EXIT_HALTED

    # Part C: SQLiteClaimStore itself raises ClaimStorageError on unwritable DB.
    ro_claims_path = tmp_path / "ro_claims" / "claims.sqlite"
    store = SQLiteClaimStore(ro_claims_path, clock=lambda: at(MON))
    os.chmod(ro_claims_path, stat.S_IRUSR)
    try:
        with pytest.raises(ClaimStorageError):
            store.claim_if_absent(
                ClaimRecord("i1", MON, "acc", "AAA", Side.BUY, 1, Decimal(50), at(MON))
            )
    finally:
        os.chmod(ro_claims_path, stat.S_IRUSR | stat.S_IWUSR)

    # Part D: append_result failure after send stops remaining batch and sets FAILED.
    w_res = world(tmp_path / "res")
    with patch.object(w_res.claims, "append_result", side_effect=OSError("fsync failed")):
        res_report = w_res.engine.run_session()
    assert res_report.status == "failed"
    assert len(w_res.broker.place_calls) == 1  # stopped immediately after first persistence failure
    assert w_res.engine.status().status is EngineStatus.FAILED
    assert cli.session_exit_code(res_report, w_res.state) == EXIT_ERROR

"""SQLiteClaimStore, the only shipped claim store, through the published suite.

Each conformance check is its own test. The SQLite-specific tests at the bottom show the
database itself refuses to release a claim, even to raw SQL.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, suppress
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from foundry_exec.core.claims import ClaimRecord, ClaimStore, SQLiteClaimStore
from foundry_exec.core.types import Side, SubmitResult, SubmitStatus
from foundry_exec.testing.claimstore_conformance import (
    CHECKS,
    PROCESS_CHECKS,
    check_eight_concurrent_processes_exactly_one_wins,
    check_eight_concurrent_threads_exactly_one_wins,
    claimstore_conformance_tests,
    process_shareable,
    run_claimstore_conformance,
)

SUITE = claimstore_conformance_tests(SQLiteClaimStore)


def test_every_check_runs_for_sqlite_including_processes() -> None:
    assert process_shareable(SQLiteClaimStore)
    assert [name for name, _ in SUITE] == [name for name, _ in CHECKS]
    assert PROCESS_CHECKS <= {name for name, _ in SUITE}


@pytest.mark.parametrize(("name", "check"), SUITE, ids=[name for name, _ in SUITE])
def test_sqlite_claimstore_conformance(name: str, check: Callable[[], None]) -> None:
    check()


def test_run_claimstore_conformance_reports_skipped_process_checks() -> None:
    # A lambda cannot be sent to a spawned process: process checks are skipped, named.
    report = run_claimstore_conformance(lambda location: SQLiteClaimStore(location))
    assert set(report.skipped) == PROCESS_CHECKS
    assert set(report.passed) == {name for name, _ in CHECKS} - PROCESS_CHECKS


class _ForgetfulStore:
    """Not a conforming store: in memory, and it lets the last claimer win."""

    def __init__(self, location: Path) -> None:
        self._claims: dict[str, ClaimRecord] = {}

    def claim_if_absent(self, claim: ClaimRecord, session_cap: int | None = None) -> bool:
        self._claims[claim.intent_id] = claim
        return True

    def append_result(
        self, intent_id: str, result: SubmitResult, at: datetime | None = None
    ) -> None:
        return None

    def get(self, intent_id: str) -> ClaimRecord | None:
        return self._claims.get(intent_id)

    def claims(self, session: date | None = None) -> list[ClaimRecord]:
        return [c for c in self._claims.values() if session in (None, c.session)]

    def results(self, intent_id: str) -> list[object]:
        return []

    def latest_status(self, intent_id: str) -> SubmitStatus | None:
        return SubmitStatus.CLAIMED if intent_id in self._claims else None

    def release(self, intent_id: str) -> None:
        self._claims.pop(intent_id, None)


def test_the_suite_fails_a_store_that_breaks_the_contract() -> None:
    with pytest.raises(AssertionError) as failed:
        run_claimstore_conformance(_ForgetfulStore, processes=False)
    text = str(failed.value)
    for name in (
        "claim_if_absent_is_atomic",
        "eight_concurrent_threads_exactly_one_wins",
        "no_release_api",
        "durable_across_reopen",
        "session_cap_under_concurrent_threads",
    ):
        assert name in text


class _CheckThenInsertStore(SQLiteClaimStore):
    """Not a conforming store: checks, pauses, then inserts with no lock between, and
    reports a win whatever the insert did."""

    def claim_if_absent(self, claim: ClaimRecord, session_cap: int | None = None) -> bool:
        if self.get(claim.intent_id) is not None:
            return False
        time.sleep(0.2)  # every racer passes the check before any of them inserts
        with closing(sqlite3.connect(self.path, timeout=30)) as db, suppress(sqlite3.Error):
            db.execute(
                "INSERT OR IGNORE INTO claims VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    claim.intent_id,
                    claim.session.isoformat(),
                    claim.account_id,
                    claim.symbol,
                    claim.side.value,
                    claim.quantity,
                    str(claim.limit_price),
                    claim.claimed_at.isoformat(),
                ),
            )
            db.commit()
        return True


@pytest.mark.parametrize(
    "check",
    [
        check_eight_concurrent_processes_exactly_one_wins,
        check_eight_concurrent_threads_exactly_one_wins,
    ],
)
def test_the_race_checks_catch_a_check_then_insert_store(
    tmp_path: Path, check: Callable[..., None]
) -> None:
    with pytest.raises(AssertionError, match="concurrent claimers won"):
        check(_CheckThenInsertStore, tmp_path / "store")


# -- SQLite-specific: the file refuses to release anything ---------------------------


def _claimed(tmp_path: Path) -> Path:
    path = tmp_path / "claims.sqlite"
    store: ClaimStore = SQLiteClaimStore(path)
    claim = ClaimRecord(
        intent_id="intent-x",
        session=date(2026, 12, 7),
        account_id="acc",
        symbol="AAA",
        side=Side.BUY,
        quantity=5,
        limit_price=Decimal("10.01"),
        claimed_at=datetime(2026, 12, 7, 15, tzinfo=UTC),
    )
    assert store.claim_if_absent(claim)
    store.append_result("intent-x", SubmitResult(SubmitStatus.UNCERTAIN, None, "timeout"))
    return path


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM claims",
        "UPDATE claims SET quantity = 1",
        "DELETE FROM results",
        "UPDATE results SET status = 'submitted'",
        "INSERT OR REPLACE INTO claims SELECT intent_id, session, account_id, symbol, side,"
        " 1, limit_price, claimed_at FROM claims",
        "REPLACE INTO results (seq, intent_id, status, broker_order_id, message, recorded_at)"
        " SELECT seq, intent_id, 'submitted', 'B-1', message, recorded_at FROM results",
    ],
)
def test_raw_sql_cannot_release_or_rewrite_a_claim(tmp_path: Path, statement: str) -> None:
    path = _claimed(tmp_path)
    with closing(sqlite3.connect(path)) as db, pytest.raises(sqlite3.DatabaseError):
        db.execute(statement)
        db.commit()
    store = SQLiteClaimStore(path)
    claim = store.get("intent-x")
    assert claim is not None and claim.quantity == 5
    assert store.latest_status("intent-x") is SubmitStatus.UNCERTAIN


def test_sqlite_store_uses_wal(tmp_path: Path) -> None:
    path = _claimed(tmp_path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

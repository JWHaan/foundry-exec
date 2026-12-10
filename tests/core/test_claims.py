from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from foundry_exec.core.claims import ClaimError, ClaimRecord, ClaimStore, SQLiteClaimStore
from foundry_exec.core.types import Side, SubmitResult, SubmitStatus

DAY = date(2026, 11, 24)
NOW = datetime(2026, 11, 24, 14, 35, tzinfo=UTC)


def claim(intent_id: str = "intent_a", session: date = DAY, symbol: str = "AAA") -> ClaimRecord:
    return ClaimRecord(intent_id, session, "acc", symbol, Side.BUY, 10, Decimal("50.08"), NOW)


def test_is_a_claim_store(tmp_path: Path) -> None:
    assert isinstance(SQLiteClaimStore(tmp_path / "c.sqlite"), ClaimStore)


def test_claim_if_absent_wins_once_and_round_trips(tmp_path: Path) -> None:
    store = SQLiteClaimStore(tmp_path / "c.sqlite")
    assert store.claim_if_absent(claim()) is True
    assert store.claim_if_absent(claim()) is False
    assert store.get("intent_a") == claim()
    assert store.get("intent_missing") is None
    assert store.latest_status("intent_a") is SubmitStatus.CLAIMED
    assert store.latest_status("intent_missing") is None


def test_session_cap_is_enforced_inside_the_claim(tmp_path: Path) -> None:
    store = SQLiteClaimStore(tmp_path / "c.sqlite")
    assert store.claim_if_absent(claim("a"), session_cap=1)
    assert not store.claim_if_absent(claim("b"), session_cap=1)
    assert store.claim_if_absent(claim("c", session=date(2026, 11, 25)), session_cap=1)
    assert store.get("b") is None


def test_results_are_append_only_and_need_a_claim(tmp_path: Path) -> None:
    store = SQLiteClaimStore(tmp_path / "c.sqlite", clock=lambda: NOW)
    store.claim_if_absent(claim())
    store.append_result("intent_a", SubmitResult(SubmitStatus.UNCERTAIN, None, "timeout"))
    store.append_result("intent_a", SubmitResult(SubmitStatus.SUBMITTED, "B1"))
    assert [r.status for r in store.results("intent_a")] == [
        SubmitStatus.UNCERTAIN,
        SubmitStatus.SUBMITTED,
    ]
    assert store.latest_status("intent_a") is SubmitStatus.SUBMITTED
    with pytest.raises(ClaimError):
        store.append_result("intent_never", SubmitResult(SubmitStatus.UNCERTAIN))


def test_no_release_api_and_sql_cannot_release(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    store = SQLiteClaimStore(path)
    store.claim_if_absent(claim())
    store.append_result("intent_a", SubmitResult(SubmitStatus.UNCERTAIN), NOW)
    for name in ("release", "delete", "update", "remove", "clear"):
        assert not hasattr(store, name)
    with sqlite3.connect(path) as db:
        for sql in (
            "DELETE FROM claims",
            "UPDATE claims SET quantity = 1",
            "DELETE FROM results",
            "UPDATE results SET status = 'claimed'",
        ):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)
    assert store.get("intent_a") is not None


def test_claims_filter_by_session_and_survive_reopen(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    SQLiteClaimStore(path).claim_if_absent(claim("a"))
    SQLiteClaimStore(path).claim_if_absent(claim("b", session=date(2026, 11, 25)))
    reopened = SQLiteClaimStore(path)
    assert [c.intent_id for c in reopened.claims(DAY)] == ["a"]
    assert {c.intent_id for c in reopened.claims()} == {"a", "b"}


def test_eight_concurrent_claimers_exactly_one_wins(tmp_path: Path) -> None:
    path = tmp_path / "c.sqlite"
    SQLiteClaimStore(path)
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        store = SQLiteClaimStore(path)
        barrier.wait()
        results.append(store.claim_if_absent(claim()))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1 and results.count(False) == 7


def test_claim_record_validation() -> None:
    with pytest.raises(ValueError):
        ClaimRecord("", DAY, "acc", "AAA", Side.BUY, 1, Decimal(1), NOW)
    with pytest.raises(ValueError):
        ClaimRecord("i", DAY, "acc", "AAA", Side.BUY, 0, Decimal(1), NOW)
    with pytest.raises(ValueError):
        ClaimRecord("i", DAY, "acc", "AAA", Side.BUY, 1, Decimal(1), datetime(2026, 1, 1))

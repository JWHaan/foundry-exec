"""Write-ahead submission claims: the record that makes "at most once" true.

Before any order reaches a broker, the engine writes a durable claim for its intent id.
Only the caller whose claim is written may send the order. A claim is **never** released,
updated or deleted: a crash, timeout or unclear reply leaves it in place, so the same
intent can never be sent twice. Broker answers are appended as separate result rows.

``ClaimStore`` is the contract; ``SQLiteClaimStore`` is the only backend that ships. Any
other backend (Postgres, Redis, ...) must pass
``foundry_exec.testing.claimstore_conformance`` before it is trusted.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from foundry_exec.core.types import (
    Clock,
    PricedOrder,
    Side,
    SubmitResult,
    SubmitStatus,
    require_aware,
    system_clock,
    to_decimal,
)


class ClaimError(RuntimeError):
    """A claim-store operation was refused (e.g. a result for an intent never claimed)."""


class ClaimStorageError(ClaimError):
    """A durable claim or result write failed (e.g. I/O or database error)."""

    def __init__(self, message: str, *, outcomes: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.outcomes: Mapping[str, Any] = MappingProxyType(dict(outcomes or {}))


@dataclass(frozen=True, slots=True)
class ClaimRecord:
    """A submission claim, written durably *before* the order is sent."""

    intent_id: str
    session: date  # the trading session the order was placed for, for good
    account_id: str
    symbol: str
    side: Side
    quantity: int
    limit_price: Decimal
    claimed_at: datetime

    def __post_init__(self) -> None:
        require_aware(self.claimed_at, "claimed_at")
        object.__setattr__(self, "side", Side(self.side))
        object.__setattr__(self, "limit_price", to_decimal(self.limit_price, "limit_price"))
        if not self.intent_id:
            raise ValueError("a claim needs an intent id")
        if type(self.quantity) is not int or self.quantity <= 0:
            raise ValueError("claim quantity must be a positive int")

    @classmethod
    def for_order(cls, order: PricedOrder, account_id: str, claimed_at: datetime) -> ClaimRecord:
        intent = order.intent
        return cls(
            intent_id=intent.intent_id,
            session=intent.session,
            account_id=account_id,
            symbol=intent.symbol,
            side=intent.side,
            quantity=intent.quantity,
            limit_price=order.limit_price,
            claimed_at=claimed_at,
        )


@dataclass(frozen=True, slots=True)
class ResultRecord:
    """One appended broker answer for a claim."""

    intent_id: str
    seq: int
    status: SubmitStatus
    broker_order_id: str | None
    message: str
    recorded_at: datetime


@runtime_checkable
class ClaimStore(Protocol):
    """Durable, append-only claims. There is deliberately no release/delete/update."""

    def claim_if_absent(self, claim: ClaimRecord, session_cap: int | None = None) -> bool:
        """Atomically write ``claim`` unless its intent id is already claimed, or the
        claim's session already holds ``session_cap`` claims. True only for the winner."""
        ...

    def append_result(
        self, intent_id: str, result: SubmitResult, at: datetime | None = None
    ) -> None:
        """Append a broker answer. Raises ``ClaimError`` if the intent was never claimed."""
        ...

    def get(self, intent_id: str) -> ClaimRecord | None: ...

    def claims(self, session: date | None = None) -> list[ClaimRecord]:
        """Every claim, or only those for ``session``, oldest first."""
        ...

    def results(self, intent_id: str) -> list[ResultRecord]:
        """Every result appended for ``intent_id``, oldest first."""
        ...

    def latest_status(self, intent_id: str) -> SubmitStatus | None:
        """None if never claimed; CLAIMED if claimed with no result yet."""
        ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS claims (
    intent_id TEXT PRIMARY KEY,
    session TEXT NOT NULL,
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    limit_price TEXT NOT NULL,
    claimed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS claims_by_session ON claims (session);
CREATE TABLE IF NOT EXISTS results (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL REFERENCES claims (intent_id),
    status TEXT NOT NULL,
    broker_order_id TEXT,
    message TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS results_by_intent ON results (intent_id);
CREATE TRIGGER IF NOT EXISTS claims_never_update BEFORE UPDATE ON claims
BEGIN SELECT RAISE(ABORT, 'claims are append-only'); END;
CREATE TRIGGER IF NOT EXISTS claims_never_delete BEFORE DELETE ON claims
BEGIN SELECT RAISE(ABORT, 'claims are never released'); END;
CREATE TRIGGER IF NOT EXISTS results_never_update BEFORE UPDATE ON results
BEGIN SELECT RAISE(ABORT, 'results are append-only'); END;
CREATE TRIGGER IF NOT EXISTS results_never_delete BEFORE DELETE ON results
BEGIN SELECT RAISE(ABORT, 'results are append-only'); END;
-- REPLACE deletes the old row without firing DELETE triggers, so refuse it up front.
CREATE TRIGGER IF NOT EXISTS claims_never_replace BEFORE INSERT ON claims
WHEN EXISTS (SELECT 1 FROM claims WHERE intent_id = NEW.intent_id)
BEGIN SELECT RAISE(ABORT, 'claims are never replaced'); END;
CREATE TRIGGER IF NOT EXISTS results_never_replace BEFORE INSERT ON results
WHEN NEW.seq IS NOT NULL AND EXISTS (SELECT 1 FROM results WHERE seq = NEW.seq)
BEGIN SELECT RAISE(ABORT, 'results are append-only'); END;
"""


class SQLiteClaimStore:
    """Claims in one SQLite file: WAL journal, ``BEGIN IMMEDIATE`` per claim.

    Safe across threads and processes sharing the file: each call opens its own
    connection, and ``BEGIN IMMEDIATE`` takes the write lock before the existence check,
    so exactly one of any number of concurrent claimers wins. Triggers refuse any
    UPDATE or DELETE, and any INSERT that would replace an existing row, so not even a
    direct SQL statement can release or rewrite a claim.
    """

    def __init__(self, path: str | Path, *, clock: Clock = system_clock) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30, isolation_level=None)) as db:
            db.execute("PRAGMA busy_timeout=30000")
            db.execute("PRAGMA synchronous=FULL")
            yield db

    # -- writes ----------------------------------------------------------------------

    def claim_if_absent(self, claim: ClaimRecord, session_cap: int | None = None) -> bool:
        if session_cap is not None and session_cap < 0:
            raise ValueError("session_cap must be non-negative")
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")  # serialises claimers across processes
                try:
                    exists = db.execute(
                        "SELECT 1 FROM claims WHERE intent_id = ?", (claim.intent_id,)
                    ).fetchone()
                    if exists is not None:
                        db.execute("ROLLBACK")
                        return False
                    if session_cap is not None:
                        (count,) = db.execute(
                            "SELECT COUNT(*) FROM claims WHERE session = ?",
                            (claim.session.isoformat(),),
                        ).fetchone()
                        if count >= session_cap:
                            db.execute("ROLLBACK")
                            return False
                    db.execute(
                        "INSERT INTO claims VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            claim.intent_id,
                            claim.session.isoformat(),
                            claim.account_id,
                            claim.symbol,
                            claim.side.value,
                            claim.quantity,
                            format(claim.limit_price, "f"),
                            claim.claimed_at.astimezone(UTC).isoformat(),
                        ),
                    )
                    db.execute("COMMIT")
                    return True
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
        except (sqlite3.Error, OSError) as exc:
            raise ClaimStorageError(f"claim write failed: {exc}") from exc

    def append_result(
        self, intent_id: str, result: SubmitResult, at: datetime | None = None
    ) -> None:
        recorded = require_aware(at if at is not None else self._clock(), "at")
        if result.status is SubmitStatus.CLAIMED:  # pragma: no cover - SubmitResult refuses
            raise ClaimError("a result cannot be 'claimed'")
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    if (
                        db.execute(
                            "SELECT 1 FROM claims WHERE intent_id = ?", (intent_id,)
                        ).fetchone()
                        is None
                    ):
                        raise ClaimError(f"{intent_id} was never claimed")
                    db.execute(
                        "INSERT INTO results (intent_id, status, broker_order_id, message,"
                        " recorded_at) VALUES (?, ?, ?, ?, ?)",
                        (
                            intent_id,
                            result.status.value,
                            result.broker_order_id,
                            result.message[:500],
                            recorded.astimezone(UTC).isoformat(),
                        ),
                    )
                    db.execute("COMMIT")
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
        except (sqlite3.Error, OSError) as exc:
            raise ClaimStorageError(f"result write failed: {exc}") from exc

    # -- reads -----------------------------------------------------------------------

    @staticmethod
    def _claim(row: tuple[object, ...]) -> ClaimRecord:
        intent_id, session, account, symbol, side, quantity, price, at = row
        return ClaimRecord(
            intent_id=str(intent_id),
            session=date.fromisoformat(str(session)),
            account_id=str(account),
            symbol=str(symbol),
            side=Side(str(side)),
            quantity=int(str(quantity)),
            limit_price=Decimal(str(price)),
            claimed_at=datetime.fromisoformat(str(at)),
        )

    def get(self, intent_id: str) -> ClaimRecord | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM claims WHERE intent_id = ?", (intent_id,)).fetchone()
        return None if row is None else self._claim(row)

    def claims(self, session: date | None = None) -> list[ClaimRecord]:
        query = "SELECT * FROM claims"
        params: tuple[str, ...] = ()
        if session is not None:
            query, params = query + " WHERE session = ?", (session.isoformat(),)
        with self._connect() as db:
            rows = db.execute(query + " ORDER BY claimed_at, intent_id", params).fetchall()
        return [self._claim(r) for r in rows]

    def results(self, intent_id: str) -> list[ResultRecord]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT intent_id, seq, status, broker_order_id, message, recorded_at"
                " FROM results WHERE intent_id = ? ORDER BY seq",
                (intent_id,),
            ).fetchall()
        return [
            ResultRecord(
                intent_id=str(i),
                seq=int(s),
                status=SubmitStatus(str(st)),
                broker_order_id=None if b is None else str(b),
                message=str(m),
                recorded_at=datetime.fromisoformat(str(t)),
            )
            for i, s, st, b, m, t in rows
        ]

    def latest_status(self, intent_id: str) -> SubmitStatus | None:
        with self._connect() as db:
            claimed = db.execute(
                "SELECT 1 FROM claims WHERE intent_id = ?", (intent_id,)
            ).fetchone()
            if claimed is None:
                return None
            row = db.execute(
                "SELECT status FROM results WHERE intent_id = ? ORDER BY seq DESC LIMIT 1",
                (intent_id,),
            ).fetchone()
        return SubmitStatus.CLAIMED if row is None else SubmitStatus(str(row[0]))

    def latest_statuses(self, intent_ids: Iterable[str] | None = None) -> dict[str, SubmitStatus]:
        """Latest status for many claimed intents using a single connection.

        When ``intent_ids`` is None, returns every claimed intent's latest status.
        Unclaimed intent ids are omitted from the returned mapping.
        """

        out: dict[str, SubmitStatus] = {}
        if intent_ids is None:
            with self._connect() as db:
                rows = db.execute(
                    "SELECT c.intent_id,"
                    " (SELECT r.status FROM results r"
                    "  WHERE r.intent_id = c.intent_id"
                    "  ORDER BY r.seq DESC LIMIT 1)"
                    " FROM claims c"
                ).fetchall()
            for iid, status in rows:
                out[str(iid)] = (
                    SubmitStatus.CLAIMED if status is None else SubmitStatus(str(status))
                )
            return out
        unique = list(dict.fromkeys(intent_ids))
        if not unique:
            return out
        with self._connect() as db:
            rows = db.execute(
                "SELECT c.intent_id,"
                " (SELECT r.status FROM results r"
                "  WHERE r.intent_id = c.intent_id"
                "  ORDER BY r.seq DESC LIMIT 1)"
                " FROM claims c"
                " WHERE c.intent_id IN (SELECT value FROM json_each(?))",
                (json.dumps(unique),),
            ).fetchall()
        for iid, status in rows:
            out[str(iid)] = SubmitStatus.CLAIMED if status is None else SubmitStatus(str(status))
        return out


def bulk_latest_statuses(
    claims: ClaimStore, intent_ids: Sequence[str]
) -> dict[str, SubmitStatus | None]:
    """Latest status per intent id, using ``claims.latest_statuses`` when available."""

    if not intent_ids:
        return {}
    bulk = getattr(claims, "latest_statuses", None)
    if callable(bulk):
        found: Mapping[str, SubmitStatus] = bulk(intent_ids)
        return {iid: found.get(iid) for iid in intent_ids}
    return {iid: claims.latest_status(iid) for iid in intent_ids}


__all__ = [
    "ClaimError",
    "ClaimRecord",
    "ClaimStorageError",
    "ClaimStore",
    "ResultRecord",
    "SQLiteClaimStore",
    "bulk_latest_statuses",
]

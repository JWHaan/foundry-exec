"""Durable engine state in one SQLite file (standard library only).

Holds the ledger baseline, stored fills, cash adjustments, the sessions whose orders
were read after their close, the halt row and an append-only audit event log. Claims
live in their own ``ClaimStore``.

One run at a time: ``run_lock()`` takes an exclusive operating-system lock on a file
next to the database (``state.sqlite.lock``), so two processes, or two engines in one
process, can never trade the same account from the same state folder at once. The
operating system releases the lock when its holder exits, even after a crash.

Halts are sticky and survive restarts:

* automation may raise a halt (SUSPENDED or KILLED) but never clear one;
* KILLED is never downgraded to SUSPENDED by automation;
* only ``resume(by=..., reason=...)``, a named human with a reason, returns to ACTIVE.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

from foundry_exec.core.claims import ClaimStore
from foundry_exec.core.recon import CashAdjustment, Fill, LedgerConflictError, LedgerState
from foundry_exec.core.types import (
    BrokerSnapshot,
    Clock,
    Position,
    SubmitStatus,
    require_aware,
    system_clock,
    to_decimal,
)


class EngineStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    KILLED = "KILLED"


class StateError(RuntimeError):
    """The state is missing, uninitialised, or belongs to another account."""


@dataclass(frozen=True, slots=True)
class HaltState:
    status: EngineStatus
    reason: str
    since: datetime
    actor: str


@dataclass(frozen=True, slots=True)
class Event:
    """One audit log entry."""

    seq: int
    at: datetime
    kind: str
    detail: Mapping[str, Any]


def _json(value: object) -> str:
    def default(item: object) -> object:
        if isinstance(item, Decimal):
            return str(item)
        if isinstance(item, datetime):
            return item.isoformat()
        if isinstance(item, set | frozenset | tuple):
            return sorted(item, key=str) if isinstance(item, set | frozenset) else list(item)
        return str(item)

    return json.dumps(value, default=default, sort_keys=True)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS baseline (
    id INTEGER PRIMARY KEY CHECK (id = 1), account_id TEXT NOT NULL,
    cash TEXT NOT NULL, positions TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fills (
    order_id TEXT PRIMARY KEY, intent_id TEXT NOT NULL,
    quantity TEXT NOT NULL, notional TEXT NOT NULL, observed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS adjustments (
    key TEXT PRIMARY KEY, kind TEXT NOT NULL, amount TEXT NOT NULL,
    observed_at TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS halt (
    id INTEGER PRIMARY KEY CHECK (id = 1), status TEXT NOT NULL,
    reason TEXT NOT NULL, since TEXT NOT NULL, actor TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
    kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settled_sessions (
    session TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS settled_never_update BEFORE UPDATE ON settled_sessions
BEGIN SELECT RAISE(ABORT, 'settled sessions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS settled_never_delete BEFORE DELETE ON settled_sessions
BEGIN SELECT RAISE(ABORT, 'settled sessions are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_never_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_never_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS adjustments_never_update BEFORE UPDATE ON adjustments
BEGIN SELECT RAISE(ABORT, 'adjustments are append-only'); END;
CREATE TRIGGER IF NOT EXISTS adjustments_never_delete BEFORE DELETE ON adjustments
BEGIN SELECT RAISE(ABORT, 'adjustments are append-only'); END;
CREATE TRIGGER IF NOT EXISTS baseline_never_update BEFORE UPDATE ON baseline
BEGIN SELECT RAISE(ABORT, 'the baseline is written once'); END;
CREATE TRIGGER IF NOT EXISTS halt_never_deleted BEFORE DELETE ON halt
BEGIN SELECT RAISE(ABORT, 'the halt row is never deleted'); END;
CREATE TRIGGER IF NOT EXISTS killed_is_sticky BEFORE UPDATE ON halt
WHEN OLD.status = 'KILLED' AND NEW.status = 'SUSPENDED'
BEGIN SELECT RAISE(ABORT, 'KILLED is never downgraded'); END;
CREATE TRIGGER IF NOT EXISTS only_humans_resume BEFORE UPDATE ON halt
WHEN NEW.status = 'ACTIVE' AND NEW.actor NOT LIKE 'human:%'
BEGIN SELECT RAISE(ABORT, 'only a human resumes'); END;
-- REPLACE deletes the old row without firing DELETE triggers, so refuse it up front.
CREATE TRIGGER IF NOT EXISTS halt_never_replaced BEFORE INSERT ON halt
WHEN EXISTS (SELECT 1 FROM halt)
BEGIN SELECT RAISE(ABORT, 'the halt row is written once, then only updated'); END;
CREATE TRIGGER IF NOT EXISTS baseline_never_replaced BEFORE INSERT ON baseline
WHEN EXISTS (SELECT 1 FROM baseline)
BEGIN SELECT RAISE(ABORT, 'the baseline is written once'); END;
CREATE TRIGGER IF NOT EXISTS adjustments_never_replaced BEFORE INSERT ON adjustments
WHEN EXISTS (SELECT 1 FROM adjustments WHERE key = NEW.key)
BEGIN SELECT RAISE(ABORT, 'adjustments are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_never_replaced BEFORE INSERT ON events
WHEN NEW.seq IS NOT NULL AND EXISTS (SELECT 1 FROM events WHERE seq = NEW.seq)
BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
"""


def _try_lock(fd: int) -> bool:
    """Take an exclusive, non-blocking lock on ``fd``. False if someone else holds it."""

    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class EngineState:
    """Ledger, halt and audit log in one SQLite file (WAL)."""

    def __init__(self, path: str | Path, *, clock: Clock = system_clock) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=30, isolation_level=None)) as db:
            db.execute("PRAGMA busy_timeout=30000")
            db.execute("PRAGMA synchronous=FULL")
            yield db

    def _now(self) -> str:
        return require_aware(self._clock(), "clock()").astimezone(UTC).isoformat()

    # -- one run at a time ------------------------------------------------------------

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def run_lock(self) -> Iterator[bool]:
        """Hold the exclusive run lock for this state folder while the block runs.

        Yields True when this caller holds it, False when another run (another process,
        or another engine in this one) already does; never waits. The lock is released
        on exit, and by the operating system if the process dies.
        """

        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            held = _try_lock(fd)
            try:
                yield held
            finally:
                if held:
                    _unlock(fd)
        finally:
            os.close(fd)

    # -- baseline -------------------------------------------------------------------

    def initialised(self) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM baseline").fetchone() is not None

    def initialise(self, snapshot: BrokerSnapshot) -> None:
        """Adopt the broker's current account as the ledger's starting point. Once only."""

        positions = [[p.symbol, str(p.quantity), str(p.price)] for p in snapshot.positions]
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if db.execute("SELECT 1 FROM baseline").fetchone():
                    raise StateError("state is already initialised; use a new location")
                db.execute(
                    "INSERT INTO baseline VALUES (1, ?, ?, ?, ?)",
                    (
                        snapshot.account_id,
                        str(snapshot.cash),
                        json.dumps(positions),
                        snapshot.observed_at.astimezone(UTC).isoformat(),
                    ),
                )
                db.execute(
                    "INSERT INTO halt VALUES (1, ?, '', ?, 'init')",
                    (EngineStatus.ACTIVE.value, self._now()),
                )
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        self.event(
            "initialised",
            {
                "account_id": snapshot.account_id,
                "cash": snapshot.cash,
                "positions": len(snapshot.positions),
            },
        )

    def account_id(self) -> str:
        with self._db() as db:
            row = db.execute("SELECT account_id FROM baseline").fetchone()
        if row is None:
            raise StateError(f"{self.path} is not initialised: run `foundry-exec init` first")
        return str(row[0])

    # -- ledger ---------------------------------------------------------------------

    def ledger(self, claims: ClaimStore) -> LedgerState:
        """Rebuild the ledger: baseline + claims + stored fills + adjustments."""

        with self._db() as db:
            base = db.execute("SELECT account_id, cash, positions, at FROM baseline").fetchone()
            if base is None:
                raise StateError(f"{self.path} is not initialised")
            fills = db.execute(
                "SELECT order_id, intent_id, quantity, notional, observed_at FROM fills"
            ).fetchall()
            adjustments = db.execute(
                "SELECT key, kind, amount, observed_at, detail FROM adjustments ORDER BY rowid"
            ).fetchall()
        records = tuple(claims.claims())
        rejected = frozenset(
            c.intent_id
            for c in records
            if claims.latest_status(c.intent_id) is SubmitStatus.REJECTED_BY_BROKER
        )
        return LedgerState(
            account_id=str(base[0]),
            baseline_positions=tuple(
                Position(str(s), Decimal(q), Decimal(p)) for s, q, p in json.loads(base[2])
            ),
            baseline_cash=Decimal(base[1]),
            baseline_at=datetime.fromisoformat(base[3]),
            claims=records,
            fills=tuple(
                Fill(o, i, Decimal(q), Decimal(n), datetime.fromisoformat(t))
                for o, i, q, n, t in fills
            ),
            adjustments=tuple(
                CashAdjustment(kind, key, Decimal(amount), datetime.fromisoformat(t), json.loads(d))
                for key, kind, amount, t, d in adjustments
            ),
            rejected_intents=rejected,
        )

    def commit_fills(self, fills: Sequence[Fill]) -> None:
        """Store cumulative fills. A stored fill only ever grows."""

        with self._db() as db:
            for f in fills:
                db.execute(
                    "INSERT INTO fills VALUES (?, ?, ?, ?, ?) ON CONFLICT(order_id) DO UPDATE"
                    " SET quantity = excluded.quantity, notional = excluded.notional,"
                    " observed_at = excluded.observed_at"
                    " WHERE CAST(excluded.quantity AS REAL) >= CAST(fills.quantity AS REAL)",
                    (
                        f.order_id,
                        f.intent_id,
                        str(f.quantity),
                        str(f.notional),
                        f.observed_at.astimezone(UTC).isoformat(),
                    ),
                )

    def record_adjustment(self, item: CashAdjustment) -> None:
        """Append a cash adjustment. The same amount again is a no-op; a different
        amount under an existing key raises ``LedgerConflictError``."""

        with self._db() as db:
            row = db.execute("SELECT amount FROM adjustments WHERE key = ?", (item.key,)).fetchone()
            if row is not None:
                if Decimal(row[0]) == item.amount:
                    return
                raise LedgerConflictError(f"{item.key} already recorded as {row[0]}")
            db.execute(
                "INSERT INTO adjustments VALUES (?, ?, ?, ?, ?)",
                (
                    item.key,
                    item.kind,
                    str(item.amount),
                    item.observed_at.astimezone(UTC).isoformat(),
                    _json(dict(item.detail)),
                ),
            )
        if item.kind == "rounding":
            covers = item.detail.get("covers", ())
            fills = len(covers) if isinstance(covers, list | tuple) else 0
            self.event("rounding_checkpoint", {"fills": fills, "residual": item.amount})
        else:
            self.event(
                "cash_adjustment", {"kind": item.kind, "key": item.key, "amount": item.amount}
            )

    def record_manual_adjustment(self, amount: object, *, by: str, reason: str) -> CashAdjustment:
        """A human books a cash movement the guard may not infer (``amount > 0`` is a
        charge). Recorded under a fresh key with who and why; never inferred."""

        if not by.strip() or not reason.strip():
            raise ValueError("a manual adjustment needs who is recording it and why")
        with self._db() as db:
            (count,) = db.execute(
                "SELECT COUNT(*) FROM adjustments WHERE kind = 'manual'"
            ).fetchone()
        item = CashAdjustment(
            "manual",
            f"manual:{count + 1}",
            to_decimal(amount, "amount"),
            datetime.fromisoformat(self._now()),
            {"by": by, "reason": reason},
        )
        self.record_adjustment(item)
        return item

    # -- sessions read after their close --------------------------------------------

    def settled_sessions(self) -> frozenset[date]:
        """Sessions whose orders a reconciliation read after the session closed, with
        nothing still open: their fills are final and stored."""

        with self._db() as db:
            rows = db.execute("SELECT session FROM settled_sessions").fetchall()
        return frozenset(date.fromisoformat(str(r[0])) for r in rows)

    def mark_settled(self, session: date) -> None:
        """Record that ``session``'s orders were read after its close. Append-only."""

        with self._db() as db:
            inserted = db.execute(
                "INSERT INTO settled_sessions VALUES (?, ?) ON CONFLICT(session) DO NOTHING",
                (session.isoformat(), self._now()),
            ).rowcount
        if inserted:
            self.event("session_settled", {"session": session.isoformat()})

    # -- halts ----------------------------------------------------------------------

    def halt_state(self) -> HaltState:
        with self._db() as db:
            row = db.execute("SELECT status, reason, since, actor FROM halt").fetchone()
        if row is None:
            raise StateError(f"{self.path} is not initialised")
        return HaltState(EngineStatus(row[0]), row[1], datetime.fromisoformat(row[2]), row[3])

    def halt(self, status: EngineStatus, reason: str, actor: str = "engine") -> None:
        """Raise a halt. KILLED is never downgraded; ACTIVE is refused (use resume)."""

        status = EngineStatus(status)
        if status is EngineStatus.ACTIVE:
            raise ValueError("automation cannot set ACTIVE; a human resumes with resume()")
        if actor.startswith("human:"):
            raise ValueError("actor names starting with 'human:' are reserved for resume()")
        current = self.halt_state()
        if current.status is EngineStatus.KILLED and status is EngineStatus.SUSPENDED:
            self.event("halt_kept", {"status": "KILLED", "ignored": status.value, "reason": reason})
            return
        with self._db() as db:
            db.execute(
                "UPDATE halt SET status = ?, reason = ?, since = ?, actor = ?",
                (status.value, reason[:1000], self._now(), actor),
            )
        self.event("halt", {"status": status.value, "reason": reason, "actor": actor})

    def resume(self, *, by: str, reason: str) -> None:
        """A named human clears a halt after reconciling the account by hand."""

        if not isinstance(by, str) or not by.strip():
            raise ValueError("resume needs the name of the human resuming")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("resume needs a reason")
        previous = self.halt_state()
        with self._db() as db:
            db.execute(
                "UPDATE halt SET status = ?, reason = ?, since = ?, actor = ?",
                (EngineStatus.ACTIVE.value, reason[:1000], self._now(), f"human:{by.strip()}"),
            )
        self.event(
            "resume", {"by": by.strip(), "reason": reason, "previous": previous.status.value}
        )

    # -- events ---------------------------------------------------------------------

    def event(self, kind: str, detail: Mapping[str, object]) -> None:
        """Append one audit event. Events are never updated or deleted."""

        with self._db() as db:
            db.execute(
                "INSERT INTO events (at, kind, detail) VALUES (?, ?, ?)",
                (self._now(), kind, _json(dict(detail))),
            )

    def events(self, limit: int | None = None, *, since_seq: int = 0) -> list[Event]:
        """Events oldest first; with ``limit``, only the most recent ``limit``."""

        query = "SELECT seq, at, kind, detail FROM events WHERE seq > ? ORDER BY seq DESC"
        params: tuple[object, ...] = (since_seq,)
        if limit is not None:
            query += " LIMIT ?"
            params += (limit,)
        with self._db() as db:
            rows = db.execute(query, params).fetchall()
        return [
            Event(int(s), datetime.fromisoformat(a), str(k), json.loads(d))
            for s, a, k, d in reversed(rows)
        ]


__all__ = ["EngineState", "EngineStatus", "Event", "HaltState", "StateError"]

"""Durable engine state in one folder: claims, ledger, halt status and an event log.

Layout::

    <state>/claims.sqlite   write-ahead order claims (never released)
    <state>/ledger.sqlite   baseline, stored fills, cash adjustments, halt, events

Everything is append-only except the halt row, and only a human clears a halt
(``StateStore.resume``). Automation may raise a halt; it may never clear one.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path

from foundry_exec.core.recon import (
    BrokerState,
    CashAdjustment,
    Claim,
    Fill,
    LedgerState,
    Position,
)
from foundry_exec.core.recon import Side as ReconSide
from foundry_exec.core.gate import ClaimLog, Status


class EngineStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    KILLED = "KILLED"


class StateError(RuntimeError):
    """The state folder is missing, uninitialised, or belongs to another account."""


@dataclass(frozen=True, slots=True)
class HaltState:
    status: EngineStatus
    reason: str
    since: str
    actor: str


def _now() -> str:
    return datetime.now(UTC).isoformat()


class StateStore:
    def __init__(self, folder: str | Path) -> None:
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.claims = ClaimLog(self.folder / "claims.sqlite")
        self._path = str(self.folder / "ledger.sqlite")
        with self._db() as db:
            db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS baseline (
                    id INTEGER PRIMARY KEY CHECK (id = 1), account TEXT NOT NULL,
                    cash REAL NOT NULL, positions TEXT NOT NULL, at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS fills (
                    order_id TEXT PRIMARY KEY, intent_id TEXT NOT NULL,
                    quantity REAL NOT NULL, notional REAL NOT NULL, observed_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS adjustments (
                    key TEXT PRIMARY KEY, kind TEXT NOT NULL, amount REAL NOT NULL,
                    observed_at TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS halt (
                    id INTEGER PRIMARY KEY CHECK (id = 1), status TEXT NOT NULL,
                    reason TEXT NOT NULL, since TEXT NOT NULL, actor TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
                    kind TEXT NOT NULL, detail TEXT NOT NULL);
                """
            )

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path, timeout=30, isolation_level=None)) as db:
            db.execute("PRAGMA busy_timeout=30000")
            yield db

    # -- baseline -------------------------------------------------------------------

    def initialise(self, snapshot: BrokerState) -> None:
        """Adopt the broker's current account as the ledger's starting point. Once only."""

        with self._db() as db:
            if db.execute("SELECT 1 FROM baseline").fetchone():
                raise StateError("state is already initialised; use a new folder to restart")
            positions = [[p.symbol, p.quantity, p.price] for p in snapshot.positions]
            db.execute(
                "INSERT INTO baseline VALUES (1, ?, ?, ?, ?)",
                (snapshot.account, snapshot.cash, json.dumps(positions),
                 snapshot.observed_at.isoformat()),
            )  # fmt: skip
            db.execute("INSERT INTO halt VALUES (1, ?, '', ?, 'init')", (EngineStatus.ACTIVE, _now()))
        self.event("initialised", {"account": snapshot.account, "cash": snapshot.cash,
                                   "positions": len(snapshot.positions)})  # fmt: skip

    def account(self) -> str:
        with self._db() as db:
            row = db.execute("SELECT account FROM baseline").fetchone()
        if row is None:
            raise StateError(f"{self.folder} is not initialised: run `foundry-exec init` first")
        return str(row[0])

    # -- ledger ---------------------------------------------------------------------

    def ledger(self) -> LedgerState:
        """Rebuild the ledger: baseline + claims + stored fills + adjustments."""

        with self._db() as db:
            base = db.execute("SELECT account, cash, positions, at FROM baseline").fetchone()
            if base is None:
                raise StateError(f"{self.folder} is not initialised")
            fills = db.execute("SELECT order_id, intent_id, quantity, notional, observed_at FROM fills").fetchall()
            adjustments = db.execute("SELECT key, kind, amount, observed_at, detail FROM adjustments").fetchall()
        rows = self.claims.rows()
        claims = tuple(
            Claim(
                intent_id=str(r["intent_id"]),
                symbol=str(r["symbol"]),
                side=ReconSide(str(r["side"])),
                quantity=float(r["quantity"]),  # type: ignore[arg-type]
                session=date.fromisoformat(str(r["session"])),
                claimed_at=datetime.fromisoformat(str(r["claimed_at"])),
            )
            for r in rows
        )
        rejected = frozenset(
            str(r["intent_id"]) for r in rows if r["status"] == Status.REJECTED_BY_BROKER.value
        )
        return LedgerState(
            account=str(base[0]),
            baseline_positions=tuple(Position(s, q, p) for s, q, p in json.loads(base[2])),
            baseline_cash=float(base[1]),
            baseline_at=datetime.fromisoformat(base[3]),
            claims=claims,
            fills=tuple(Fill(o, i, q, n, datetime.fromisoformat(t)) for o, i, q, n, t in fills),
            adjustments=tuple(
                CashAdjustment(kind, key, amount, datetime.fromisoformat(t), json.loads(d))
                for key, kind, amount, t, d in adjustments
            ),
            rejected_intents=rejected,
        )

    def with_observed_fills(self, ledger: LedgerState, snapshot: BrokerState) -> LedgerState:
        """The ledger plus fills the broker reports now, for claimed orders only.

        Nothing is persisted: call ``commit_fills`` only after a CLEAN reconciliation.
        """

        claimed = {c.intent_id for c in ledger.claims}
        stored = {f.order_id: f for f in ledger.fills}
        for order in snapshot.orders:
            if order.text not in claimed or order.filled_quantity <= 0:
                continue
            prior = stored.get(order.order_id)
            if prior is not None and prior.quantity > order.filled_quantity:
                continue  # reconciliation flags a fill that went backwards
            stored[order.order_id] = Fill(
                order.order_id,
                order.text,
                order.filled_quantity,
                order.filled_quantity * float(order.avg_fill_price or 0.0),
                snapshot.observed_at,
            )
        return replace(ledger, fills=tuple(stored.values()))

    def commit_fills(self, ledger: LedgerState) -> None:
        with self._db() as db:
            for f in ledger.fills:
                db.execute(
                    "INSERT INTO fills VALUES (?, ?, ?, ?, ?) ON CONFLICT(order_id) DO UPDATE"
                    " SET quantity = excluded.quantity, notional = excluded.notional,"
                    " observed_at = excluded.observed_at WHERE excluded.quantity >= fills.quantity",
                    (f.order_id, f.intent_id, f.quantity, f.notional, f.observed_at.isoformat()),
                )

    def record_adjustment(self, item: CashAdjustment) -> None:
        with self._db() as db:
            db.execute(
                "INSERT OR IGNORE INTO adjustments VALUES (?, ?, ?, ?, ?)",
                (item.key, item.kind, item.amount, item.observed_at.isoformat(),
                 json.dumps(dict(item.detail), default=str)),
            )  # fmt: skip
        self.event("cash_adjustment", {"kind": item.kind, "key": item.key, "amount": item.amount})

    # -- halts ----------------------------------------------------------------------

    def halt_state(self) -> HaltState:
        with self._db() as db:
            row = db.execute("SELECT status, reason, since, actor FROM halt").fetchone()
        if row is None:
            raise StateError(f"{self.folder} is not initialised")
        return HaltState(EngineStatus(row[0]), row[1], row[2], row[3])

    def halt(self, status: EngineStatus, reason: str, actor: str = "engine") -> None:
        """Raise a halt. KILLED is never downgraded to SUSPENDED by automation."""

        if status is EngineStatus.ACTIVE:
            raise ValueError("automation cannot set ACTIVE; a human resumes with resume()")
        current = self.halt_state()
        if current.status is EngineStatus.KILLED and status is EngineStatus.SUSPENDED:
            return
        with self._db() as db:
            db.execute(
                "UPDATE halt SET status = ?, reason = ?, since = ?, actor = ?",
                (status.value, reason[:500], _now(), actor),
            )
        self.event("halt", {"status": status.value, "reason": reason, "actor": actor})

    def resume(self, *, by: str, reason: str) -> None:
        """A human clears a halt after reconciling the account by hand."""

        if not by.strip() or not reason.strip():
            raise ValueError("resume needs who is resuming and why")
        with self._db() as db:
            db.execute(
                "UPDATE halt SET status = ?, reason = ?, since = ?, actor = ?",
                (EngineStatus.ACTIVE.value, reason[:500], _now(), f"human:{by}"),
            )
        self.event("resume", {"by": by, "reason": reason})

    # -- events ---------------------------------------------------------------------

    def event(self, kind: str, detail: Mapping[str, object]) -> None:
        with self._db() as db:
            db.execute(
                "INSERT INTO events (at, kind, detail) VALUES (?, ?, ?)",
                (_now(), kind, json.dumps(dict(detail), default=str, sort_keys=True)),
            )

    def events(self, limit: int = 50) -> list[tuple[str, str, dict[str, object]]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT at, kind, detail FROM events ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
        return [(a, k, json.loads(d)) for a, k, d in reversed(rows)]


__all__ = ["EngineStatus", "HaltState", "StateError", "StateStore"]

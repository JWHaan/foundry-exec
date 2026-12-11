"""The execution engine: your strategy says what, this code decides whether.

``run_session`` does, in order, stopping at the first step that says no:

0. **One run at a time.** It takes the state folder's exclusive run lock (see
   ``EngineState.run_lock``) for the whole session; if another run holds it, this one
   is ``skipped`` before reading anything, so two overlapping runs can never both send.
1. **Halt check.** A SUSPENDED or KILLED engine places nothing until a human resumes it.
2. **Pre-trade reconcile.** Ledger against broker. Any break suspends; a broker order
   with no claim of ours kills. Earlier sessions whose orders no reconciliation read
   after their close are read first, so a fill nobody saw in its own session is stored
   (a skipped or late end-of-day reconcile does not leave the engine stuck).
3. **Strategy.** ``target_weights`` runs on a read-only context. If it raises or
   returns anything malformed, the session places no orders (and nothing halts).
4. **Judge** (optional): veto names, scale the book down, or pause.
5. **Size, audit, risk, price** in the gate. The auditor (optional) can only approve,
   shrink or reject; hard limits apply after it; stale quotes withhold orders.
6. **Claim, then send** each order at most once. The halt row is read again before
   each order, so a halt raised meanwhile (by another process) stops the sends.
7. **Post-trade reconcile**, with the same halting rules.

New orders also wait while any order of the session is still open at the broker, or
while any claim of the session has an uncertain outcome and no visible broker order.

``end_of_day`` reconciles once more after the close. ``preflight`` checks readiness
without writing anything. Every step is appended to the audit event log.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from foundry_exec.core.broker import Broker, BrokerError
from foundry_exec.core.calendar import SessionCalendar, us_equities
from foundry_exec.core.claims import (
    ClaimStorageError,
    ClaimStore,
    SQLiteClaimStore,
    bulk_latest_statuses,
)
from foundry_exec.core.data import InMemoryMarketData, MarketData
from foundry_exec.core.gate import OrderGate, RiskLimits, SendOutcome
from foundry_exec.core.recon import (
    Break,
    BreakType,
    Fill,
    GuardResult,
    LedgerConflictError,
    LedgerState,
    Reconciliation,
    ReconGuard,
    Verdict,
    explain,
)
from foundry_exec.core.review import (
    MAX_REVIEW_ITEMS,
    Auditor,
    Judge,
    review_cap,
    run_audit,
    run_judge,
)
from foundry_exec.core.status import is_open
from foundry_exec.core.store import EngineState, EngineStatus, HaltState, StateError
from foundry_exec.core.strategy import Strategy, StrategyContext, validate_targets
from foundry_exec.core.types import (
    ZERO,
    BrokerOrder,
    BrokerSnapshot,
    Clock,
    Quote,
    SubmitResult,
    SubmitStatus,
    system_clock,
)


class CancelRefusedError(PermissionError):
    """The engine only cancels orders whose client tag is one of its own claims."""


#: The reason a run reports when another run holds the state folder's lock.
LOCK_HELD = "another run holds this state folder's run lock"


@dataclass(frozen=True, slots=True)
class CatchUp:
    """What reading earlier, unsettled sessions found (see ``Engine._catch_up``)."""

    sessions: tuple[date, ...] = ()
    fills: tuple[Fill, ...] = ()
    unmatched: tuple[str, ...] = ()  # broker order ids with no claim of ours
    breaks: tuple[tuple[date, Break], ...] = ()  # historical order integrity breaks
    orders: tuple[BrokerOrder, ...] = ()  # filled orders caught up (fee evidence)


NO_CATCH_UP = CatchUp()


def open_state_folder(
    folder: str | Path, *, clock: Clock = system_clock
) -> tuple[SQLiteClaimStore, EngineState]:
    """``<folder>/claims.sqlite`` and ``<folder>/state.sqlite``, created if missing."""

    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    return (
        SQLiteClaimStore(root / "claims.sqlite", clock=clock),
        EngineState(root / "state.sqlite", clock=clock),
    )


# --------------------------------------------------------------------------- reports


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True, slots=True)
class PreflightReport:
    checks: tuple[Check, ...]

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)

    def summary(self) -> str:
        lines = [f"preflight: {'OK' if self.ok else 'FAILED'}"]
        lines += [f"  [{'ok' if c.ok else 'FAIL'}] {c.name}: {c.detail}" for c in self.checks]
        return "\n".join(lines)


@dataclass
class SessionReport:
    session: date
    #: traded | dry_run | no_orders | halted | skipped | strategy_error
    status: str
    reason: str = ""
    book_value: Decimal | None = None
    targets: dict[str, float] = field(default_factory=dict)
    planned: int = 0
    rejected: dict[str, str] = field(default_factory=dict)  # intent id or symbol -> reason
    priced: list[dict[str, Any]] = field(default_factory=list)
    #: Orders the auditor shrank: intent id -> symbol, side, planned, approved, reason.
    shrunk: dict[str, dict[str, Any]] = field(default_factory=dict)
    outcomes: dict[str, SendOutcome] = field(default_factory=dict)
    guard: list[str] = field(default_factory=list)
    review: list[str] = field(default_factory=list)

    @property
    def results(self) -> dict[str, str]:
        """Intent id -> outcome text, for every order handed to the broker path."""

        return {iid: o.summary for iid, o in self.outcomes.items()}

    def summary(self) -> str:
        head = f"session {self.session.isoformat()}: {self.status}"
        lines = [head + (f" ({self.reason})" if self.reason else "")]
        if self.book_value is not None:
            lines.append(f"  book value {self.book_value:,.2f}")
        if self.planned:
            lines.append(f"  planned {self.planned} orders, priced {len(self.priced)}")
        lines += [f"  review: {note}" for note in self.review]
        for item in self.shrunk.values():
            why = f" ({item['reason']})" if item["reason"] else ""
            lines.append(
                f"  auditor shrank {item['side']} {item['symbol']} "
                f"{item['planned']} -> {item['approved']}{why}"
            )
        for key, why in sorted(self.rejected.items()):
            lines.append(f"  not sent {key[-14:]}: {why}")
        for order in self.priced:
            outcome = self.outcomes.get(order["intent_id"])
            text = outcome.summary if outcome else "not sent (dry run)"
            lines.append(
                f"  {order['side']:4} {order['quantity']:>6} {order['symbol']:<6} "
                f"limit {order['limit']:>10} -> {text}"
            )
        lines += [f"  guard {g}" for g in self.guard]
        return "\n".join(lines)


# ---------------------------------------------------------------------------- engine


class Engine:
    """Runs one strategy against one broker account, fail-closed.

    ``claims`` and ``state`` are durable stores (see ``open_state_folder``). ``judge``
    and ``auditor`` are optional reviewer callables. ``clock`` is the only source of
    time; pass a fixed or manual clock for deterministic runs.
    """

    def __init__(
        self,
        strategy: Strategy,
        broker: Broker,
        claims: ClaimStore,
        state: EngineState,
        data: MarketData | None = None,
        limits: RiskLimits | None = None,
        judge: Judge | None = None,
        auditor: Auditor | None = None,
        calendar: SessionCalendar | None = None,
        clock: Clock = system_clock,
        *,
        review_timeout: float | None = None,
        max_review_items: int = MAX_REVIEW_ITEMS,
    ) -> None:
        self.strategy = strategy
        self.broker = broker
        self.claims = claims
        self.state = state
        self.data: MarketData = data if data is not None else InMemoryMarketData()
        self.limits = limits or RiskLimits()
        self.judge = judge
        self.auditor = auditor
        self.calendar = calendar or us_equities()
        self.clock = clock
        self.review_timeout = review_timeout
        self.max_review_items = review_cap(max_review_items)  # lower only, never above 40
        self.guard = ReconGuard(self.calendar)
        self.gate = OrderGate(
            self.limits,
            claims,
            broker.account_id,
            strategy=str(getattr(strategy, "name", "strategy")),
            clock=clock,
            calendar=self.calendar,
        )

    # -- setup ---------------------------------------------------------------------

    def _session(self, now: datetime | None = None) -> date:
        return self.calendar.session_for(now or self.clock())

    def initialise(self) -> None:
        """Adopt the broker account's current state as the ledger baseline. Once only."""

        if self.state.initialised():
            raise StateError("state is already initialised; use a new location")
        self.state.initialise(self.broker.snapshot(self._session()))

    def _check_account(self) -> None:
        bound = self.state.account_id()
        if bound != self.broker.account_id:
            raise StateError(
                f"state belongs to account {bound}, broker is {self.broker.account_id}"
            )

    def status(self) -> HaltState:
        return self.state.halt_state()

    def resume(self, *, by: str, reason: str) -> None:
        """A named human clears a halt. Automation never calls this."""

        self.state.resume(by=by, reason=reason)

    # -- reconciliation ------------------------------------------------------------

    def _read_snapshot(self, session: date) -> BrokerSnapshot:
        snapshot = self.broker.snapshot(session)
        if not isinstance(snapshot, BrokerSnapshot):
            raise BrokerError(f"snapshot returned {type(snapshot).__name__}")
        return snapshot

    def _halt_for(self, verdict: Verdict, reason: str) -> None:
        if verdict is Verdict.KILL:
            self.state.halt(EngineStatus.KILLED, reason)
        elif verdict is Verdict.SUSPEND:
            self.state.halt(EngineStatus.SUSPENDED, reason)

    def reconcile(self, label: str = "reconcile") -> Verdict:
        """Reconcile now. Records explained fees/financing and observed fills of our
        own orders; suspends on any break, kills on an unclaimed broker order.

        Raises ``BrokerError`` if the broker cannot be read (nothing is halted then:
        every send is preceded by a pre-trade reconcile that must succeed).
        """

        self._check_account()
        now = self.clock()
        try:
            snapshot, catch_up = self._observe(self._session(now), now, record=True)
        except Exception as exc:
            self.state.event(f"{label}_unavailable", {"error": f"{type(exc).__name__}: {exc}"})
            if isinstance(exc, BrokerError):
                raise
            raise BrokerError(str(exc)) from exc
        return self._reconcile_snapshot(label, snapshot, now, catch_up)

    def _observe(
        self, session: date, now: datetime, *, record: bool
    ) -> tuple[BrokerSnapshot, CatchUp]:
        """Read ``session``'s snapshot and catch up earlier unsettled sessions."""

        snapshot = self._read_snapshot(session)
        return snapshot, self._catch_up(session, now, record=record)

    @staticmethod
    def _final(snapshot: BrokerSnapshot, recon: Reconciliation) -> bool:
        """Nothing open, nothing unclaimed and no order inconsistent with its claim."""

        return (
            not recon.unmatched_orders
            and not any(is_open(o.state) for o in snapshot.orders)
            and not any(b.type is BreakType.ORDER_ORPHAN for b in recon.breaks)
        )

    def _catch_up(self, current: date, now: datetime, *, record: bool) -> CatchUp:
        """Read every earlier session that has claims but whose orders no reconciliation
        read after its close (an end-of-day reconcile that was skipped, ran late, or
        found the broker down). Their fills are final, so they are stored now; without
        this a fill nobody saw in its own session would be a break for good.

        A session is marked settled once read after its close with nothing open, no
        order inconsistent with its claim and no unclaimed order. With ``record`` False
        nothing is written (dry runs, preflight). A failed read raises.
        """

        settled = self.state.settled_sessions()
        pending = sorted(
            {c.session for c in self.claims.claims()} - settled - {current},
        )
        days = [d for d in pending if d < current and self.calendar.is_closed(d, now)]
        if not days:
            return NO_CATCH_UP
        account = self.state.account_id()
        fills: list[Fill] = []
        unmatched: list[str] = []
        breaks: list[tuple[date, Break]] = []
        orders: list[BrokerOrder] = []
        for day in days:
            snapshot = self._read_snapshot(day)
            if snapshot.account_id != account:
                raise BrokerError(f"snapshot for {day} is for account {snapshot.account_id}")
            ledger = self.state.ledger(self.claims).with_fills(fills)
            recon = self.guard.reconcile(ledger, snapshot, now)
            fills.extend(recon.new_fills)
            new_fill_ids = {f.order_id for f in recon.new_fills}
            orders.extend(o for o in snapshot.orders if o.order_id in new_fill_ids)
            unmatched.extend(recon.unmatched_orders)
            order_breaks = [b for b in recon.breaks if b.type is BreakType.ORDER_ORPHAN]
            breaks.extend((day, b) for b in order_breaks)
            if record:
                self.state.commit_fills(recon.new_fills)
                self.state.event(
                    "catch_up",
                    {
                        "session": day.isoformat(),
                        "orders": len(snapshot.orders),
                        "new_fills": len(recon.new_fills),
                        "unmatched": list(recon.unmatched_orders),
                        "breaks": [b.detail for b in order_breaks],
                    },
                )
                if self._final(snapshot, recon):
                    self.state.mark_settled(day)
        return CatchUp(
            tuple(days), tuple(fills), tuple(sorted(set(unmatched))), tuple(breaks), tuple(orders)
        )

    def _check_only(
        self, snapshot: BrokerSnapshot, now: datetime, catch_up: CatchUp
    ) -> GuardResult:
        """The guard's verdict on ``snapshot`` without recording anything."""

        ledger: LedgerState = self.state.ledger(self.claims).with_fills(catch_up.fills)
        result = self.guard.check(ledger, snapshot, now, extra_orders=catch_up.orders)
        if catch_up.unmatched:
            return GuardResult(Verdict.KILL, result.reconciliation)
        if catch_up.breaks and result.verdict is Verdict.CLEAN:
            return GuardResult(Verdict.SUSPEND, result.reconciliation)
        return result

    def _reconcile_snapshot(
        self, label: str, snapshot: BrokerSnapshot, now: datetime, catch_up: CatchUp
    ) -> Verdict:
        if snapshot.account_id != self.state.account_id():
            reason = f"{label}: broker snapshot is for account {snapshot.account_id}"
            self.state.event(label, {"verdict": "suspend", "detail": reason})
            self.state.halt(EngineStatus.SUSPENDED, reason)
            return Verdict.SUSPEND
        try:
            ledger = self.state.ledger(self.claims).with_fills(catch_up.fills)
            result: GuardResult = self.guard.check(
                ledger, snapshot, now, extra_orders=catch_up.orders
            )
        except Exception as exc:  # bad inputs fail closed
            reason = f"{label}: reconciliation failed: {type(exc).__name__}: {exc}"
            self.state.event(label, {"verdict": "suspend", "detail": reason})
            self.state.halt(EngineStatus.SUSPENDED, reason)
            return Verdict.SUSPEND
        verdict = result.verdict
        detail = explain(result)
        if catch_up.unmatched:
            verdict = Verdict.KILL
            detail += "".join(
                f"\n  unmatched_broker_order earlier-session broker order {order_id}"
                " has no claimed intent"
                for order_id in catch_up.unmatched
            )
        if catch_up.breaks:
            if verdict is Verdict.CLEAN:
                verdict = Verdict.SUSPEND
            detail += "".join(
                f"\n  {b.type.value} earlier-session ({day.isoformat()}) {b.detail}"
                for day, b in catch_up.breaks
            )
        try:
            for item in result.adjustments:
                self.state.record_adjustment(item)
        except LedgerConflictError as exc:
            verdict, detail = Verdict.SUSPEND, f"{detail}\n  conflict: {exc}"
        self.state.commit_fills(result.reconciliation.new_fills)
        recon = result.reconciliation
        self.state.event(
            label,
            {
                "verdict": verdict.value,
                "detail": detail,
                "broker_cash": recon.broker_cash,
                "projected_cash": recon.projected_cash,
                "new_fills": len(recon.new_fills),
                "orders": len(snapshot.orders),
            },
        )
        if (
            self.calendar.is_closed(snapshot.session, now)
            and self._final(snapshot, recon)
            and self.claims.claims(snapshot.session)
        ):
            # Read after its close with nothing open: this session's fills are final.
            self.state.mark_settled(snapshot.session)
        lines = "; ".join(line.strip() for line in detail.splitlines())
        self._halt_for(verdict, f"{label}: {lines}"[:900])
        return verdict

    def end_of_day(self) -> Verdict:
        """Reconcile after the close with the same halting rules. Works while halted.

        Run at any time after the close, even past midnight or days later: sessions
        not yet read after their close are caught up first (see ``_catch_up``).
        """

        return self.reconcile("end_of_day")

    # -- preflight -----------------------------------------------------------------

    def preflight(self) -> PreflightReport:
        """Readiness, read-only: writes nothing, records nothing, halts nothing."""

        checks: list[Check] = []
        now = self.clock()
        session = self._session(now)
        try:
            bound = self.state.account_id()
            ok = bound == self.broker.account_id
            checks.append(Check("account", ok, f"state {bound}, broker {self.broker.account_id}"))
        except StateError as exc:
            checks.append(Check("account", False, str(exc)))
            return PreflightReport(tuple(checks))
        halt = self.state.halt_state()
        checks.append(
            Check(
                "halt",
                halt.status is EngineStatus.ACTIVE,
                f"{halt.status.value}: {halt.reason}" if halt.reason else halt.status.value,
            )
        )
        trading = self.calendar.is_trading_day(session)
        closed = self.calendar.is_closed(session, now)
        is_open_now = self.calendar.is_open(now)
        if not trading:
            session_detail = f"{session.isoformat()} not a trading day"
        elif closed:
            session_detail = f"{session.isoformat()} closed (after regular hours)"
        elif is_open_now:
            session_detail = f"{session.isoformat()} open (regular hours)"
        else:
            session_detail = (
                f"{session.isoformat()} pre-open "
                f"(orders blocked until {self.calendar.open_time.strftime('%H:%M')} ET)"
            )
        checks.append(Check("session", trading and not closed, session_detail))
        try:
            snapshot, catch_up = self._observe(session, now, record=False)
            checks.append(
                Check(
                    "broker",
                    snapshot.account_id == bound,
                    f"cash {snapshot.cash}, {len(snapshot.positions)} positions,"
                    f" {len(snapshot.orders)} orders today",
                )
            )
        except Exception as exc:
            checks.append(Check("broker", False, f"{type(exc).__name__}: {exc}"))
            return PreflightReport(tuple(checks))
        try:
            result = self._check_only(snapshot, now, catch_up)
            would = "".join(
                f"; would record {a.kind} {a.amount}"
                for a in result.adjustments
                if a.kind != "rounding"
            )
            if catch_up.fills:
                would += f"; would store {len(catch_up.fills)} fill(s) from earlier sessions"
            if catch_up.unmatched:
                would += f"; unclaimed earlier-session orders {', '.join(catch_up.unmatched)}"
            if catch_up.breaks:
                would += "; earlier-session order breaks: " + "; ".join(
                    f"{day.isoformat()}: {b.detail}" for day, b in catch_up.breaks
                )
            summary_lines = [line.strip() for line in explain(result.reconciliation).splitlines()]
            recon_detail = (
                summary_lines[0] if result.verdict is Verdict.CLEAN else "; ".join(summary_lines)
            )
            checks.append(
                Check(
                    "reconcile",
                    result.verdict is Verdict.CLEAN,
                    recon_detail + would,
                )
            )
        except Exception as exc:
            checks.append(Check("reconcile", False, f"{type(exc).__name__}: {exc}"))
        try:
            tradable = frozenset(self.strategy.universe) | snapshot.held_symbols()
            quotes = self.broker.quotes(sorted(tradable))
            fresh = self._fresh_quotes(quotes, tradable, self.clock())
            missing = sorted(tradable - set(fresh))
            checks.append(
                Check(
                    "quotes",
                    not missing,
                    f"{len(fresh)}/{len(tradable)} fresh"
                    + (f"; missing or stale: {', '.join(missing[:10])}" if missing else ""),
                )
            )
        except Exception as exc:
            checks.append(Check("quotes", False, f"{type(exc).__name__}: {exc}"))
        return PreflightReport(tuple(checks))

    # -- one session ---------------------------------------------------------------

    def _fresh_quotes(
        self, quotes: Mapping[str, Quote], tradable: frozenset[str], now: datetime
    ) -> dict[str, Quote]:
        """Quotes that are usable and at most ``max_quote_age`` old at ``now``.

        ``now`` must be read after the quotes arrive: a quote stamped later than the
        moment we asked for it is normal, one stamped later than its arrival is not.
        """

        fresh: dict[str, Quote] = {}
        for symbol, quote in quotes.items():
            if symbol not in tradable or not isinstance(quote, Quote) or quote.symbol != symbol:
                continue
            age = now - quote.at
            if timedelta(0) <= age <= self.limits.max_quote_age and quote.usable:
                fresh[symbol] = quote
        return fresh

    def _unresolved_claims(self, session: date, snapshot: BrokerSnapshot) -> list[str]:
        """This session's claims whose outcome is unknown (UNCERTAIN, or claimed with no
        recorded result) and whose order the broker does not show. Until reconciliation
        resolves them, no new order is sent: a re-sized order for the same name would
        otherwise act as a retry of an order that may already exist."""

        visible = {o.client_tag for o in snapshot.orders if o.client_tag}
        unknown = (SubmitStatus.UNCERTAIN, SubmitStatus.CLAIMED)
        missing = [c.intent_id for c in self.claims.claims(session) if c.intent_id not in visible]
        statuses = bulk_latest_statuses(self.claims, missing)
        return [iid for iid in missing if statuses.get(iid) in unknown]

    def run_session(self, *, dry_run: bool = False) -> SessionReport:
        """One trading session. ``dry_run`` plans and prices but writes nothing.

        A live run holds the state folder's run lock throughout; if another run holds
        it, this one returns ``skipped`` without reading or writing anything else.
        """

        if dry_run:
            return self._run_session(dry_run=True)
        with self.state.run_lock() as held:
            if not held:
                return SessionReport(self._session(), "skipped", LOCK_HELD)
            return self._run_session(dry_run=False)

    def _may_send(self) -> bool:
        """A fresh read of the halt row: another process may have halted us."""

        return self.state.halt_state().status is EngineStatus.ACTIVE

    def _run_session(self, *, dry_run: bool) -> SessionReport:
        self._check_account()
        now = self.clock()
        session = self._session(now)
        report = SessionReport(session, "skipped")
        if not self.calendar.is_trading_day(session):
            report.reason = "not a trading day"
            return report
        if self.calendar.is_closed(session, now):
            report.reason = "session already closed"
            return report
        halt = self.state.halt_state()
        if halt.status is not EngineStatus.ACTIVE:
            report.status, report.reason = "halted", f"{halt.status.value}: {halt.reason}"
            return report

        # -- pre-trade reconcile (earlier unsettled sessions are caught up first)
        try:
            snapshot, catch_up = self._observe(session, now, record=not dry_run)
        except Exception as exc:
            report.status, report.reason = "no_orders", f"broker unavailable: {exc}"
            if not dry_run:
                self.state.event("pre_trade_unavailable", {"error": str(exc)})
            return report
        if dry_run:
            try:
                checked_res = self._check_only(snapshot, now, catch_up)
                verdict = checked_res.verdict
                detail_lines = [
                    line.strip() for line in explain(checked_res.reconciliation).splitlines()
                ]
                extra = "; ".join(detail_lines[1:]) if len(detail_lines) > 1 else ""
                if catch_up.unmatched:
                    extra = (extra + "; " if extra else "") + (
                        f"unclaimed earlier-session orders: {', '.join(catch_up.unmatched)}"
                    )
                if catch_up.breaks:
                    extra = (extra + "; " if extra else "") + "; ".join(
                        f"{day.isoformat()}: {b.detail}" for day, b in catch_up.breaks
                    )
            except Exception as exc:
                verdict = Verdict.SUSPEND
                extra = f"{type(exc).__name__}: {exc}"
            note = f"pre-trade {verdict.value} (dry run, not recorded)"
            if extra and verdict is not Verdict.CLEAN:
                note += f": {extra}"
            report.guard.append(note)
            if verdict is not Verdict.CLEAN:
                report.status, report.reason = "no_orders", f"pre-trade reconcile: {verdict.value}"
                return report
        else:
            verdict = self._reconcile_snapshot("pre_trade", snapshot, now, catch_up)
            report.guard.append(f"pre-trade {verdict.value}")
            if verdict is not Verdict.CLEAN:
                report.status = "halted"
                report.reason = f"pre-trade reconcile: {verdict.value}"
                return report

        # -- what we hold, what we may trade, at what prices
        if any(is_open(o.state) for o in snapshot.orders):
            report.status, report.reason = "no_orders", "orders from this session are still open"
            return report
        unresolved = self._unresolved_claims(session, snapshot)
        if unresolved:
            report.status = "no_orders"
            report.reason = (
                f"{len(unresolved)} order(s) with an uncertain outcome are not yet visible"
                " at the broker"
            )
            return report
        if any(p.quantity != int(p.quantity) for p in snapshot.positions):
            report.status, report.reason = "no_orders", "fractional positions are not supported"
            return report
        positions = {p.symbol: int(p.quantity) for p in snapshot.positions if p.quantity != 0}
        try:
            tradable = frozenset(str(s) for s in self.strategy.universe) | frozenset(positions)
        except Exception as exc:
            return self._strategy_error(report, exc, dry_run)
        try:
            quotes = self.broker.quotes(sorted(tradable))
        except Exception as exc:
            report.status, report.reason = "no_orders", f"quotes unavailable: {exc}"
            return report
        fresh = self._fresh_quotes(quotes, tradable, self.clock())
        prices = {s: q.mid for s, q in fresh.items()}
        missing = sorted(s for s in positions if s not in prices)
        if missing:
            report.status = "no_orders"
            report.reason = f"no fresh quote for held {', '.join(missing)}"
            return report
        book = snapshot.cash + sum((q * prices[s] for s, q in positions.items()), ZERO)
        report.book_value = book
        if book <= 0:
            report.status, report.reason = "no_orders", "book value is not positive"
            return report

        # -- strategy
        data = self.data
        ctx = StrategyContext(
            session=session,
            now=now,
            book_value=float(book),
            positions=positions,
            prices={s: float(p) for s, p in prices.items()},
            quotes=fresh,
            universe=tuple(sorted(tradable)),
            _bars=lambda symbol, count: data.bars(symbol, session, count),
        )
        try:
            targets = validate_targets(self.strategy.target_weights(ctx), tradable)
        except Exception as exc:
            return self._strategy_error(report, exc, dry_run)
        report.targets = targets

        # -- judge, size, audit, risk, price
        float_prices = dict(ctx.prices)
        judged = run_judge(
            self.judge,
            session=session,
            now=now,
            book_value=float(book),
            targets=targets,
            positions=positions,
            prices=float_prices,
            timeout=self.review_timeout,
            max_items=self.max_review_items,
        )
        report.review += list(judged.fallbacks)
        judgment = judged.decision
        if judgment.pause:
            report.review.append(
                "judge paused the session" + (f": {judgment.reason}" if judgment.reason else "")
            )
        plan = self.gate.plan(
            session=session,
            targets=targets,
            positions=positions,
            prices=prices,
            book_value=book,
            judgment=judgment,
            tradable=tradable,
        )
        report.planned = len(plan.intents)
        audited = run_audit(
            self.auditor,
            plan.intents,
            session=session,
            now=now,
            book_value=float(book),
            positions=positions,
            prices=float_prices,
            timeout=self.review_timeout,
            max_items=self.max_review_items,
        )
        report.review += list(audited.fallbacks)
        decision = self.gate.enforce_audit(plan.intents, audited.verdicts)
        planned_by_id = {i.intent_id: i for i in plan.intents}
        report.shrunk = {
            iid: {
                "symbol": planned_by_id[iid].symbol,
                "side": planned_by_id[iid].side.value,
                "planned": planned,
                "approved": approved,
                "reason": why,
            }
            for iid, (planned, approved, why) in decision.shrunk.items()
        }
        checked = self.gate.risk_check(
            decision.allowed,
            positions=positions,
            prices=prices,
            book_value=book,
            cash=snapshot.cash,
        )
        pricing = self.gate.price(checked.allowed, fresh)
        report.rejected = {
            **plan.rejected,
            **decision.rejected,
            **checked.rejected,
            **pricing.withheld,
        }
        report.priced = [
            {
                "intent_id": o.intent_id,
                "symbol": o.symbol,
                "side": o.side.value,
                "quantity": o.quantity,
                "limit": o.limit_text,
            }
            for o in pricing.orders
        ]
        if dry_run:
            report.status = "dry_run"
            quote_faults = [
                k
                for k, v in sorted(report.rejected.items())
                if v in ("no_price", "no_quote", "stale_quote", "bad_quote")
                or v.startswith("invalid:")
            ]
            risk_or_audit_faults = [
                f"{planned_by_id[k].symbol if k in planned_by_id else k}: {v}"
                for k, v in sorted(report.rejected.items())
                if v not in ("below_rebalance_band", "vetoed")
            ]
            if not pricing.orders:
                if judgment.pause:
                    report.reason = "judge paused the session"
                elif quote_faults:
                    report.reason = f"no usable quotes for targets: {', '.join(quote_faults[:10])}"
                elif risk_or_audit_faults:
                    report.reason = "all planned orders rejected: " + "; ".join(
                        risk_or_audit_faults[:5]
                    )
                else:
                    report.reason = "nothing to trade"
            elif not self.calendar.is_open(self.clock()):
                report.reason = "outside regular trading hours (would not send live)"
            return report
        self.state.event(
            "plan",
            {
                "session": session.isoformat(),
                "targets": len(targets),
                "planned": report.planned,
                "priced": len(pricing.orders),
                "rejected": report.rejected,
                "review": report.review,
                "shrunk": report.shrunk,
                "gross_scale": judgment.gross_scale,
                "vetoes": sorted(judgment.vetoes),
            },
        )
        if not pricing.orders:
            report.status = "no_orders"
            quote_faults = [
                k
                for k, v in sorted(report.rejected.items())
                if v in ("no_price", "no_quote", "stale_quote", "bad_quote")
                or v.startswith("invalid:")
            ]
            if judgment.pause:
                report.reason = "judge paused the session"
            elif quote_faults:
                report.reason = f"no usable quotes for targets: {', '.join(quote_faults[:10])}"
            else:
                report.reason = "nothing to trade"
            return report

        # -- claim, then send once (each send re-reads halt & market hours atomically)
        try:
            report.outcomes = self.gate.execute(
                pricing, self.broker.place, self._may_send, raise_on_storage_error=True
            )
        except ClaimStorageError as exc:
            report.outcomes = dict(exc.outcomes)
            for order in pricing.orders:
                outcome = report.outcomes.get(order.intent_id)
                if outcome is None:
                    continue
                with suppress(OSError, sqlite3.Error):
                    self.state.event(
                        "send" if outcome.sent else "not_sent",
                        {
                            "intent_id": order.intent_id,
                            "symbol": order.symbol,
                            "side": order.side.value,
                            "quantity": order.quantity,
                            "limit": order.limit_text,
                            "outcome": outcome.summary,
                        },
                    )
            with suppress(OSError, sqlite3.Error):
                self.state.event("claim_storage_error", {"error": str(exc)})
            with suppress(OSError, sqlite3.Error):
                self.state.halt(EngineStatus.FAILED, str(exc))
            report.status = "failed"
            report.reason = str(exc)[:500]
            return report
        for order in pricing.orders:
            outcome = report.outcomes[order.intent_id]
            self.state.event(
                "send" if outcome.sent else "not_sent",
                {
                    "intent_id": order.intent_id,
                    "symbol": order.symbol,
                    "side": order.side.value,
                    "quantity": order.quantity,
                    "limit": order.limit_text,
                    "outcome": outcome.summary,
                },
            )
        if any(o.sent for o in report.outcomes.values()):
            report.status = "traded"
        elif any(o.reason == "engine halted" for o in report.outcomes.values()):
            halt = self.state.halt_state()
            report.status = "halted"
            report.reason = f"halted before sending: {halt.status.value}: {halt.reason}"[:500]
        elif any(o.reason == "outside regular trading hours" for o in report.outcomes.values()):
            report.status = "no_orders"
            report.reason = "outside regular trading hours"
            return report
        elif any(o.reason.startswith("send check failed") for o in report.outcomes.values()):
            why = next(
                o.reason
                for o in report.outcomes.values()
                if o.reason.startswith("send check failed")
            )
            with suppress(OSError, sqlite3.Error):
                self.state.halt(EngineStatus.FAILED, why)
            report.status = "failed"
            report.reason = why
            return report
        else:
            reasons = sorted({o.reason for o in report.outcomes.values() if o.reason})
            report.status = "no_orders"
            report.reason = "; ".join(reasons) if reasons else "no orders sent"
            return report

        # -- post-trade reconcile
        try:
            post = self._reconcile_snapshot(
                "post_trade", self._read_snapshot(session), self.clock(), NO_CATCH_UP
            )
            report.guard.append(f"post-trade {post.value}")
        except Exception as exc:
            self.state.event("post_trade_unavailable", {"error": f"{type(exc).__name__}: {exc}"})
            report.guard.append("post-trade unavailable (the next pre-trade reconcile decides)")
        return report

    def _strategy_error(
        self, report: SessionReport, exc: Exception, dry_run: bool
    ) -> SessionReport:
        report.status, report.reason = "strategy_error", f"{type(exc).__name__}: {exc}"[:500]
        if not dry_run:
            self.state.event(
                "strategy_error", {"session": report.session.isoformat(), "error": report.reason}
            )
        return report

    # -- cancel --------------------------------------------------------------------

    def cancel(self, order_id: str, *, session: date | None = None) -> SubmitResult:
        """Cancel one broker order, only if its client tag is one of our claims.

        Raises ``CancelRefusedError`` for an order we cannot find in ``session``'s
        orders (default: today) or did not claim. Never retried; an exception from the
        broker is reported as UNCERTAIN.
        """

        self._check_account()
        with self.state.run_lock() as held:
            if not held:
                self.state.event("cancel_refused", {"order_id": order_id, "reason": LOCK_HELD})
                raise CancelRefusedError(f"refusing to cancel {order_id}: {LOCK_HELD}")
            return self._cancel(order_id, session)

    def _cancel(self, order_id: str, session: date | None) -> SubmitResult:
        day = session or self._session()
        snapshot = self._read_snapshot(day)
        order = next((o for o in snapshot.orders if o.order_id == order_id), None)
        if order is None or not order.client_tag or self.claims.get(order.client_tag) is None:
            why = "not found" if order is None else f"tag {order.client_tag!r} is not our claim"
            self.state.event("cancel_refused", {"order_id": order_id, "reason": why})
            raise CancelRefusedError(f"refusing to cancel {order_id}: {why}")
        try:
            result = self.broker.cancel(order_id)
            if not isinstance(result, SubmitResult):
                result = SubmitResult(SubmitStatus.UNCERTAIN, order_id, "unrecognised reply")
        except Exception as exc:
            result = SubmitResult(SubmitStatus.UNCERTAIN, order_id, f"{type(exc).__name__}: {exc}")
        self.state.event(
            "cancel",
            {"order_id": order_id, "intent_id": order.client_tag, "status": result.status.value},
        )
        return result

    def record_cash_correction(self, amount: object, *, by: str, reason: str) -> None:
        """A human books a cash movement the guard may not infer. Does not resume."""

        self.state.record_manual_adjustment(amount, by=by, reason=reason)


__all__ = [
    "LOCK_HELD",
    "CancelRefusedError",
    "CatchUp",
    "Check",
    "Engine",
    "PreflightReport",
    "SessionReport",
    "open_state_folder",
]

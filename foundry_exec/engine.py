"""The execution engine: your strategy says what, this code decides whether.

One ``run_session`` call does, in order:

1. **Halt check.** A SUSPENDED or KILLED engine places nothing until a human resumes it.
2. **Pre-trade guard.** Reconcile the ledger against the broker. Any break suspends; an
   order the ledger never claimed kills.
3. **Strategy.** Your ``target_weights`` runs on a read-only context. If it raises or
   returns anything malformed, the session places no orders.
4. **Reviewer (optional).** May veto names, scale the book down, or shrink/reject
   orders. Can never add risk.
5. **Gate.** Code sizes every order, applies hard limits, prices a marketable limit from
   a fresh quote, writes a durable claim, then sends each order exactly once.
6. **Post-trade guard.** Reconcile again, with the same halting rules.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from foundry_exec.core.recon import (
    ET,
    OrderState,
    ReconGuard,
    SessionCalendar,
    Verdict,
    explain,
)
from foundry_exec.core.gate import (
    Judgment,
    OrderGate,
    Quote,
    RiskLimits,
    SubmitResult,
)

from foundry_exec.broker import Broker
from foundry_exec.calendar import is_trading_day, us_equities
from foundry_exec.review import PAUSE, ApproveAll, Reviewer
from foundry_exec.store import EngineStatus, StateError, StateStore
from foundry_exec.strategy import (
    InMemoryMarketData,
    MarketData,
    Strategy,
    StrategyContext,
    validate_targets,
)


@dataclass
class SessionReport:
    session: str
    status: str  # traded | dry_run | no_orders | halted | skipped | strategy_error
    reason: str = ""
    book_value: float = 0.0
    targets: dict[str, float] = field(default_factory=dict)
    planned: int = 0
    rejected: dict[str, str] = field(default_factory=dict)  # intent id or symbol -> reason
    priced: list[dict[str, Any]] = field(default_factory=list)
    results: dict[str, str] = field(default_factory=dict)  # intent id -> outcome
    guard: list[str] = field(default_factory=list)

    def summary(self) -> str:
        lines = [f"session {self.session}: {self.status}" + (f" ({self.reason})" if self.reason else "")]
        if self.book_value:
            lines.append(f"  book value {self.book_value:,.2f}")
        if self.planned:
            lines.append(f"  planned {self.planned} orders, priced {len(self.priced)}")
        for key, why in sorted(self.rejected.items()):
            lines.append(f"  not sent {key[-12:]}: {why}")
        for order in self.priced:
            outcome = self.results.get(order["intent_id"], "not sent (dry run)")
            lines.append(
                f"  {order['side']:4} {order['quantity']:>6} {order['symbol']:<6} "
                f"limit {order['limit']:>10} -> {outcome}"
            )
        lines += [f"  guard {g}" for g in self.guard]
        return "\n".join(lines)


@dataclass
class Engine:
    strategy: Strategy
    broker: Broker
    store: StateStore
    data: MarketData = field(default_factory=lambda: InMemoryMarketData({}))
    limits: RiskLimits = field(default_factory=RiskLimits)
    reviewer: Reviewer = field(default_factory=ApproveAll)
    calendar: SessionCalendar = field(default_factory=us_equities)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        self.guard = ReconGuard(self.calendar)
        self.gate = OrderGate(
            self.limits,
            self.store.claims,
            acc_id=self.broker.account_id,
            strategy=self.strategy.name,
            clock=self.clock,
        )

    # -- setup ----------------------------------------------------------------------

    def initialise(self) -> None:
        """Adopt the broker account's current state as the ledger baseline."""

        now = self.clock()
        self.store.initialise(self.broker.snapshot(now.astimezone(ET).date()))

    def _check_account(self) -> None:
        if self.store.account() != self.broker.account_id:
            raise StateError(
                f"state folder belongs to account {self.store.account()}, "
                f"broker is {self.broker.account_id}"
            )

    # -- reconciliation -------------------------------------------------------------

    def reconcile(self, label: str = "reconcile") -> Verdict:
        """Reconcile now. Records explained fees/financing, halts on any other break."""

        self._check_account()
        now = self.clock()
        snapshot = self.broker.snapshot(now.astimezone(ET).date())
        ledger = self.store.with_observed_fills(self.store.ledger(), snapshot)
        result = self.guard.check(ledger, snapshot, now)
        for item in result.adjustments:
            self.store.record_adjustment(item)
            ledger = ledger.with_adjustment(item)
        verdict = result.verdict
        self.store.event(label, {"verdict": verdict.value, "detail": explain(result)})
        if verdict is Verdict.CLEAN:
            self.store.commit_fills(ledger)
        elif verdict is Verdict.KILL:
            self.store.halt(EngineStatus.KILLED, f"{label}: {explain(result)}")
        else:
            self.store.halt(EngineStatus.SUSPENDED, f"{label}: {explain(result)}")
        self._last_explain = explain(result)
        return verdict

    # -- one session ----------------------------------------------------------------

    def run_session(self, *, dry_run: bool = False) -> SessionReport:
        self._check_account()
        now = self.clock()
        session = now.astimezone(ET).date()
        report = SessionReport(session.isoformat(), "skipped")
        if not is_trading_day(self.calendar, session):
            report.reason = "not a trading day"
            return report
        if self.calendar.is_closed(session, now):
            report.reason = "session already closed"
            return report

        halt = self.store.halt_state()
        if halt.status is not EngineStatus.ACTIVE:
            report.status, report.reason = "halted", f"{halt.status.value}: {halt.reason}"
            return report

        verdict = self.reconcile("pre_trade_guard")
        report.guard.append(f"pre-trade {verdict.value}")
        if verdict is not Verdict.CLEAN:
            report.status, report.reason = "halted", self._last_explain.splitlines()[0]
            return report

        snapshot = self.broker.snapshot(session)
        if any(o.state in (OrderState.WORKING, OrderState.PARTIAL) for o in snapshot.orders):
            report.status, report.reason = "no_orders", "orders from this session are still working"
            return report
        if any(p.quantity != int(p.quantity) for p in snapshot.positions):
            report.status, report.reason = "no_orders", "fractional positions are not supported"
            return report
        positions = {p.symbol: int(p.quantity) for p in snapshot.positions if p.quantity}

        symbols = sorted(set(self.strategy.universe) | set(positions))
        quotes: Mapping[str, Quote] = self.broker.quotes(symbols)
        prices = {s: _mid(q) for s, q in quotes.items() if _mid(q) is not None}
        missing = [s for s in positions if s not in prices]
        if missing:
            report.status, report.reason = "no_orders", f"no usable quote for held {missing}"
            return report
        book_value = snapshot.cash + sum(q * prices[s] for s, q in positions.items())
        report.book_value = book_value
        if not math.isfinite(book_value) or book_value <= 0:
            report.status, report.reason = "no_orders", "book value is not positive"
            return report

        ctx = StrategyContext(
            session=session,
            now=now,
            book_value=book_value,
            positions=dict(positions),
            prices=dict(prices),
            _history=lambda symbol, bars: self.data.closes(symbol, session, bars),
        )
        try:
            targets = validate_targets(self.strategy.target_weights(ctx), self.strategy.universe)
        except Exception as exc:
            report.status, report.reason = "strategy_error", f"{type(exc).__name__}: {exc}"
            self.store.event("strategy_error", {"session": report.session, "error": report.reason})
            return report
        report.targets = targets

        try:
            judgment = self.reviewer.judge(ctx, targets)
        except Exception:
            judgment = PAUSE
        if not isinstance(judgment, Judgment):
            judgment = PAUSE
        intents = self.gate.plan(
            session=session, targets=targets, positions=positions, prices=prices,
            book_value=book_value, judgment=judgment,
        )  # fmt: skip
        # Rebalance band: drop dust trades (below the minimum order size) unless they
        # close a position entirely. Stops fee-sized drift turning into 1-share churn.
        dust = {
            i.intent_id: "below_rebalance_band"
            for i in intents
            if i.notional < self.limits.min_order_notional
            and not (targets.get(i.symbol, 0.0) == 0.0 or i.symbol in judgment.vetoes)
        }
        intents = tuple(i for i in intents if i.intent_id not in dust)
        report.planned = len(intents)
        try:
            verdicts = dict(self.reviewer.audit(ctx, intents))
        except Exception:
            verdicts = {}
        audited = self.gate.audit(intents, verdicts)
        checked = self.gate.risk_check(
            audited.allowed, positions=positions, prices=prices, book_value=book_value
        )
        pricing = self.gate.price(checked.allowed, quotes)
        report.rejected = {**dust, **audited.rejected, **checked.rejected, **pricing.withheld}
        report.priced = [
            {"intent_id": o.intent.intent_id, "symbol": o.intent.symbol,
             "side": o.intent.side.value, "quantity": o.intent.quantity, "limit": o.limit_price}
            for o in pricing.orders
        ]  # fmt: skip
        if judgment.pause:
            report.reason = "reviewer paused the session"
        if dry_run:
            report.status = "dry_run"
            return report
        if not pricing.orders:
            report.status = "no_orders"
            report.reason = report.reason or "nothing to trade after limits"
            return report

        outcomes = self.gate.execute_orders(pricing, self.broker.place)
        report.results = {
            iid: (r.status.value + (f" {r.broker_order_id}" if r.broker_order_id else "")
                  if isinstance(r, SubmitResult) else r)
            for iid, r in outcomes.items()
        }  # fmt: skip
        report.status = "traded"
        self.store.event("session", {"session": report.session, "results": report.results})

        verdict = self.reconcile("post_trade_guard")
        report.guard.append(f"post-trade {verdict.value}")
        return report


def _mid(quote: Quote) -> float | None:
    if not (math.isfinite(quote.bid) and math.isfinite(quote.ask)) or not 0 < quote.bid <= quote.ask:
        return None
    return round((quote.bid + quote.ask) / 2, 6)


__all__ = ["Engine", "SessionReport"]

"""The deterministic order gate: the only path from targets to the broker.

"Strategies and reviewers decide what. Code decides whether." Each stage works per
order, so one bad order never takes down the others (incident 2026-11-20, where one
order failing the execution contract failed the whole batch):

1. ``plan``: size orders in code from target weights. Only symbols in the tradable
   universe (configured universe plus symbols held at the broker) are ever planned;
   targets and planned quantities can never widen it (incident 2026-11-20, BF.B).
   A judge can only remove names (vetoes) or shrink the book (scale 1.0 / 0.5 / 0.0,
   or pause).
2. ``enforce_audit``: apply per-order verdicts. Approve, shrink to a strictly smaller
   positive int, or reject. Anything else, including a missing verdict, rejects.
3. ``risk_check``: hard limits in a fixed order, exits first.
4. ``price``: a marketable limit from a fresh quote. Withheld when the quote is missing,
   stale (``Quote.at`` older than ``max_quote_age``, or in the future), crossed, or
   outside the price collar.
5. ``execute``: for each order, check the engine may still send (it is not halted),
   then write a durable claim; only the winner calls ``place``, exactly once. An
   exception or unclear reply is recorded UNCERTAIN and is never retried;
   reconciliation decides what happened. A lost claim race sends nothing.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import MappingProxyType

from foundry_exec.core.calendar import SessionCalendar
from foundry_exec.core.claims import (
    ClaimRecord,
    ClaimStorageError,
    ClaimStore,
    bulk_latest_statuses,
)
from foundry_exec.core.review import GROSS_SCALES, AuditAction, JudgeDecision, OrderVerdict
from foundry_exec.core.types import (
    CENT,
    ZERO,
    Clock,
    Intent,
    PricedOrder,
    Quote,
    Side,
    SubmitResult,
    SubmitStatus,
    system_clock,
    to_decimal,
)

#: A configured single-name limit above this is refused outright.
CONCENTRATION_CEILING = 0.40


@dataclass(frozen=True, slots=True)
class RiskLimits:
    """Hard limits. Weights are fractions of book value; notionals are in account currency."""

    max_position_weight: float = 0.05
    max_gross: float = 1.0
    max_net: float = 0.20
    min_order_notional: float = 500.0
    max_order_notional: float = 10_000.0
    max_orders_per_session: int = 150
    max_turnover: float = 0.50
    min_price: float = 1.0
    max_quote_age: timedelta = timedelta(minutes=5)
    price_collar: float = 0.03
    limit_buffer_bps: int = 10

    def __post_init__(self) -> None:
        if not 0 < self.max_position_weight <= CONCENTRATION_CEILING:
            raise ValueError(f"max_position_weight must be in (0, {CONCENTRATION_CEILING}]")
        if not 0 < self.max_gross <= 2.0 or not 0 <= self.max_net <= self.max_gross:
            raise ValueError("need 0 < max_gross <= 2 and 0 <= max_net <= max_gross")
        if not 0 < self.min_order_notional <= self.max_order_notional:
            raise ValueError("need 0 < min_order_notional <= max_order_notional")
        if self.max_orders_per_session < 1 or not 0 < self.max_turnover <= 2.0:
            raise ValueError("bad order cap or turnover limit")
        if self.min_price <= 0:
            raise ValueError("min_price must be positive")
        if not timedelta(0) < self.max_quote_age <= timedelta(minutes=30):
            raise ValueError("max_quote_age must be in (0, 30 minutes]")
        if not 0 < self.price_collar <= 0.05 or not 0 <= self.limit_buffer_bps <= 100:
            raise ValueError("price_collar must be in (0, 0.05] and buffer in [0, 100] bps")


def _d(value: object) -> Decimal:
    return to_decimal(value)


def intent_id(session: date, strategy: str, symbol: str, side: Side, quantity: int) -> str:
    """Stable id from the order's economics: the same order on the same day, same id."""

    canonical = json.dumps(
        [session.isoformat(), strategy, symbol, Side(side).value, int(quantity)],
        separators=(",", ":"),
    )
    return "intent_" + hashlib.sha256(canonical.encode()).hexdigest()[:24]


@dataclass(frozen=True, slots=True)
class Plan:
    intents: tuple[Intent, ...]
    rejected: Mapping[str, str] = field(default_factory=dict)  # symbol -> reason


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: tuple[Intent, ...]
    rejected: Mapping[str, str] = field(default_factory=dict)  # intent id -> reason
    #: Orders the auditor shrank: intent id -> (planned qty, approved qty, reason).
    shrunk: Mapping[str, tuple[int, int, str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Pricing:
    orders: tuple[PricedOrder, ...]
    withheld: Mapping[str, str] = field(default_factory=dict)  # intent id -> reason


@dataclass(frozen=True, slots=True)
class SendOutcome:
    """What happened to one priced order in ``execute``."""

    intent_id: str
    symbol: str
    sent: bool  # place() was called (exactly once)
    result: SubmitResult | None
    reason: str = ""  # why it was not sent, or a note on recording

    @property
    def summary(self) -> str:
        if self.result is None:
            return f"not sent: {self.reason}"
        text = self.result.status.value
        if self.result.broker_order_id:
            text += f" {self.result.broker_order_id}"
        return text + (f" ({self.reason})" if self.reason else "")


def _err(exc: BaseException) -> str:
    return f"invalid: {type(exc).__name__}: {exc}"[:200]


class OrderGate:
    """Sizes, limits, prices, claims and sends. Holds no broker reference itself:
    ``execute`` is handed the place callable, so nothing upstream can reach it."""

    def __init__(
        self,
        limits: RiskLimits,
        claims: ClaimStore,
        account_id: str,
        *,
        strategy: str = "default",
        clock: Clock = system_clock,
        calendar: SessionCalendar | None = None,
    ) -> None:
        self.limits = limits
        self.claims = claims
        self.account_id = account_id
        self.strategy = strategy
        self.clock = clock
        self.calendar = calendar

    # -- 1. plan -------------------------------------------------------------------

    def plan(
        self,
        *,
        session: date,
        targets: Mapping[str, float],
        positions: Mapping[str, int],
        prices: Mapping[str, Decimal],
        book_value: Decimal,
        judgment: JudgeDecision,
        tradable: Iterable[str],
    ) -> Plan:
        """Orders moving ``positions`` toward ``targets`` (signed weights of book value).

        A veto keeps a name at its current position; a scale below 1 shrinks every
        target; a pause, or any scale other than 1.0 / 0.5 / 0.0, plans nothing.
        Trades below ``min_order_notional`` are dropped unless they close a position.
        """

        universe = frozenset(tradable)
        if (
            not isinstance(judgment, JudgeDecision)
            or judgment.pause is not False
            or isinstance(judgment.gross_scale, bool)
            or judgment.gross_scale not in GROSS_SCALES
        ):
            return Plan((), MappingProxyType({s: "paused" for s in sorted(targets)}))
        scale = to_decimal(judgment.gross_scale, "gross_scale")
        vetoes = frozenset(judgment.vetoes) & frozenset(targets)  # can't add names
        minimum = _d(self.limits.min_order_notional)
        book = _d(book_value)
        intents: list[Intent] = []
        rejected: dict[str, str] = {}
        for symbol in sorted(set(targets) | set(positions)):
            try:
                if symbol not in universe:
                    rejected[symbol] = "outside_universe"
                    continue
                if symbol in vetoes:
                    rejected[symbol] = "vetoed"
                    continue
                current = int(positions.get(symbol, 0))
                weight = to_decimal(targets.get(symbol, ZERO), "weight") * scale
                price = prices.get(symbol)
                if price is None or _d(price) <= 0:
                    if weight != 0 or current != 0:
                        rejected[symbol] = "no_price"
                    continue
                price = _d(price)
                target = int(weight * book / price)  # truncates toward zero
                delta = target - current
                if delta == 0:
                    continue
                quantity = abs(delta)
                if quantity * price < minimum and target != 0:
                    rejected[symbol] = "below_rebalance_band"
                    continue
                side = Side.BUY if delta > 0 else Side.SELL
                intents.append(
                    Intent(
                        intent_id=intent_id(session, self.strategy, symbol, side, quantity),
                        session=session,
                        symbol=symbol,
                        side=side,
                        quantity=quantity,
                        reference_price=price,
                        reduce_only=abs(target) < abs(current) and target * current >= 0,
                    )
                )
            except Exception as exc:  # one bad name never takes down the others
                rejected[symbol] = _err(exc)
        return Plan(tuple(intents), MappingProxyType(rejected))

    # -- 2. audit ------------------------------------------------------------------

    @staticmethod
    def enforce_audit(intents: Iterable[Intent], verdicts: Mapping[str, object]) -> Decision:
        """Apply per-order verdicts. Missing, unknown-shaped or enlarging verdicts reject.
        Verdicts for intent ids not in ``intents`` are ignored."""

        allowed: list[Intent] = []
        rejected: dict[str, str] = {}
        shrunk: dict[str, tuple[int, int, str]] = {}
        for intent in intents:
            raw = verdicts.get(intent.intent_id)
            if raw is None:
                rejected[intent.intent_id] = "audit_missing"
            elif not isinstance(raw, OrderVerdict):
                rejected[intent.intent_id] = "audit_invalid"
            elif raw.action == AuditAction.APPROVE and raw.qty is None:
                allowed.append(intent)
            elif raw.action == AuditAction.REJECT:
                rejected[intent.intent_id] = "audit_reject"
            elif (
                raw.action == AuditAction.SHRINK
                and type(raw.qty) is int
                and 0 < raw.qty < intent.quantity
            ):
                allowed.append(replace(intent, quantity=raw.qty))
                shrunk[intent.intent_id] = (intent.quantity, raw.qty, str(raw.reason)[:200])
            else:
                rejected[intent.intent_id] = "audit_invalid"  # e.g. a "shrink" that grows
        return Decision(tuple(allowed), MappingProxyType(rejected), MappingProxyType(shrunk))

    # -- 3. risk -------------------------------------------------------------------

    def risk_check(
        self,
        intents: Iterable[Intent],
        *,
        positions: Mapping[str, int],
        prices: Mapping[str, Decimal],
        book_value: Decimal,
        cash: Decimal | None = None,
    ) -> Decision:
        """Hard limits at reference prices, applied in a fixed order (exits first).

        Uses pessimistic provisional risk accounting: unconfirmed risk-reducing orders
        never free gross exposure, net capacity or buying power for risk-increasing
        orders in the same batch. An order is accepted only if the worst-case book
        stays within every limit, or the order strictly reduces an existing position.
        """

        items = list(intents)
        book = _d(book_value)
        if book <= 0:
            return Decision((), MappingProxyType({i.intent_id: "no_book_value" for i in items}))
        limits = self.limits
        max_weight, max_gross = _d(limits.max_position_weight), _d(limits.max_gross)
        max_net, max_turnover = _d(limits.max_net), _d(limits.max_turnover)
        min_notional, max_notional = _d(limits.min_order_notional), _d(limits.max_order_notional)
        min_price = _d(limits.min_price)
        marks = {s: _d(p) for s, p in prices.items()}
        projected = {s: int(q) for s, q in positions.items()}
        pessimistic = dict(projected)
        confirmed_cash = _d(cash) if cash is not None else None
        reserved_cash = ZERO
        session_counts: dict[date, int] = {}
        session_turnover: dict[date, Decimal] = {}
        allowed: list[Intent] = []
        rejected: dict[str, str] = {}

        def worst_exposure(
            proj: Mapping[str, int], pess: Mapping[str, int]
        ) -> tuple[Decimal, Decimal]:
            symbols = set(proj) | set(pess)
            gross_val = sum(
                (
                    max(abs(proj.get(s, 0)), abs(pess.get(s, 0))) * marks.get(s, ZERO)
                    for s in symbols
                ),
                ZERO,
            )
            proj_net = sum((proj.get(s, 0) * marks.get(s, ZERO) for s in symbols), ZERO)
            pess_net = sum((pess.get(s, 0) * marks.get(s, ZERO) for s in symbols), ZERO)
            return gross_val / book, max(abs(proj_net), abs(pess_net)) / book

        ordered = sorted(items, key=lambda i: (not i.reduce_only, i.symbol, i.intent_id))
        for intent in ordered:
            try:
                if intent.session not in session_counts:
                    prior_claims = self.claims.claims(intent.session)
                    session_counts[intent.session] = len(prior_claims)
                    statuses = bulk_latest_statuses(
                        self.claims, [c.intent_id for c in prior_claims]
                    )
                    session_turnover[intent.session] = sum(
                        (
                            c.quantity * c.limit_price
                            for c in prior_claims
                            if statuses.get(c.intent_id) is not SubmitStatus.REJECTED_BY_BROKER
                        ),
                        ZERO,
                    )
                reason = None
                before_qty = projected.get(intent.symbol, 0)
                after_qty = before_qty + intent.side.sign * intent.quantity
                reduces = abs(after_qty) < abs(before_qty) and after_qty * before_qty >= 0
                after_proj = dict(projected)
                after_proj[intent.symbol] = after_qty
                after_pess = dict(pessimistic)
                if not reduces:
                    # Only propagate exposure increases (never credit unconfirmed reductions).
                    pess_before = pessimistic.get(intent.symbol, 0)
                    if before_qty != 0 and after_qty * before_qty < 0:
                        if abs(after_qty) > abs(pess_before):
                            after_pess[intent.symbol] = after_qty
                    else:
                        after_pess[intent.symbol] = pess_before + intent.side.sign * intent.quantity
                _, prev_net = worst_exposure(projected, pessimistic)
                gross, net = worst_exposure(after_proj, after_pess)
                worst_qty = max(
                    abs(after_proj.get(intent.symbol, 0)),
                    abs(after_pess.get(intent.symbol, 0)),
                )
                weight = worst_qty * intent.reference_price / book
                needs_cash = (
                    confirmed_cash is not None
                    and not reduces
                    and intent.side is Side.BUY
                    and max_gross <= Decimal(1)
                    and reserved_cash + intent.notional > confirmed_cash
                )
                if intent.quantity <= 0:
                    reason = "quantity"
                elif intent.reference_price < min_price:
                    reason = "min_price"
                elif intent.notional > max_notional:
                    reason = "max_order_notional"
                elif intent.notional < min_notional and not reduces:
                    reason = "min_order_notional"
                elif session_counts[intent.session] >= limits.max_orders_per_session:
                    reason = "session_order_cap"
                elif not reduces and weight > max_weight:
                    reason = "position_weight"
                elif not reduces and gross > max_gross:
                    reason = "gross_exposure"
                elif not reduces and net > max_net and net > prev_net:
                    reason = "net_exposure"
                elif needs_cash:
                    reason = "buying_power"
                elif (session_turnover[intent.session] + intent.notional) / book > max_turnover:
                    reason = "turnover"
            except Exception as exc:
                reason = _err(exc)
            if reason is not None:
                rejected[intent.intent_id] = reason
                continue
            allowed.append(intent)
            projected = after_proj
            pessimistic = after_pess
            if not reduces and intent.side is Side.BUY:
                reserved_cash += intent.notional
            session_turnover[intent.session] += intent.notional
            session_counts[intent.session] += 1
        return Decision(tuple(allowed), MappingProxyType(rejected))

    # -- 4. price ------------------------------------------------------------------

    def price(self, intents: Iterable[Intent], quotes: Mapping[str, Quote]) -> Pricing:
        """Marketable limits: ask + buffer to buy, bid - buffer to sell, within the collar.
        Stale, future-dated, crossed or missing quotes withhold the order."""

        now = self.clock()
        buffer = Decimal(self.limits.limit_buffer_bps) / Decimal(10_000)
        collar = _d(self.limits.price_collar)
        orders: list[PricedOrder] = []
        withheld: dict[str, str] = {}
        for intent in intents:
            try:
                quote = quotes.get(intent.symbol)
                if quote is None:
                    withheld[intent.intent_id] = "no_quote"
                    continue
                if not isinstance(quote, Quote) or quote.symbol != intent.symbol:
                    withheld[intent.intent_id] = "bad_quote"
                    continue
                age = now - quote.at
                if age < timedelta(0) or age > self.limits.max_quote_age:
                    withheld[intent.intent_id] = "stale_quote"
                    continue
                if not quote.usable:
                    withheld[intent.intent_id] = "bad_quote"
                    continue
                if intent.side is Side.BUY:
                    limit = (quote.ask * (1 + buffer)).quantize(CENT, ROUND_CEILING)
                else:
                    limit = (quote.bid * (1 - buffer)).quantize(CENT, ROUND_FLOOR)
                if limit <= 0 or abs(limit / intent.reference_price - 1) > collar:
                    withheld[intent.intent_id] = "price_collar"
                    continue
                orders.append(PricedOrder(intent, limit))
            except Exception as exc:
                withheld[intent.intent_id] = _err(exc)
        return Pricing(tuple(orders), MappingProxyType(withheld))

    # -- 5. claim, then send once --------------------------------------------------

    def execute(
        self,
        pricing: Pricing | Sequence[PricedOrder],
        place: Callable[[PricedOrder], SubmitResult],
        may_send: Callable[[], bool] | None = None,
        *,
        raise_on_storage_error: bool = False,
    ) -> dict[str, SendOutcome]:
        """Claim each order durably, then call ``place`` once for each claim won.

        ``place`` must tag the order with ``order.intent_id``. Never retries: an
        exception or unclear reply is recorded as UNCERTAIN and left to reconciliation.
        ``may_send`` is asked before each claim; once it answers anything but True (or
        raises), no further order is claimed or sent (the engine passes a fresh read of
        its halt row, so a halt raised by another process mid-run stops the batch).
        When a ``calendar`` is configured, regular market hours are asserted atomically
        right before each claim is written.
        """

        orders = pricing.orders if isinstance(pricing, Pricing) else tuple(pricing)
        outcomes: dict[str, SendOutcome] = {}
        stopped = ""
        storage_cause: BaseException | None = None
        for order in orders:
            iid, symbol = order.intent_id, order.symbol
            if iid in outcomes:
                continue  # the same intent twice in one batch: the first decides
            if not stopped and may_send is not None:
                try:
                    allowed = may_send() is True
                except Exception as exc:
                    allowed = False
                    stopped = f"send check failed: {type(exc).__name__}: {exc}"[:200]
                if not allowed:
                    stopped = stopped or "engine halted"
            now = self.clock()
            if not stopped and self.calendar is not None and not self.calendar.is_open(now):
                stopped = "outside regular trading hours"
            if stopped:
                outcomes[iid] = SendOutcome(iid, symbol, False, None, stopped)
                continue
            try:
                claim = ClaimRecord.for_order(order, self.account_id, now)
            except Exception as exc:  # malformed order: isolate per order
                outcomes[iid] = SendOutcome(iid, symbol, False, None, f"claim failed: {exc}")
                continue
            try:
                won = self.claims.claim_if_absent(
                    claim, session_cap=self.limits.max_orders_per_session
                )
            except Exception as exc:  # storage write failure: halt remaining sends
                stopped = f"claim failed: {type(exc).__name__}: {exc}"[:200]
                storage_cause = exc
                outcomes[iid] = SendOutcome(iid, symbol, False, None, stopped)
                continue
            if not won:
                try:
                    reason = "already_claimed" if self.claims.get(iid) else "session_order_cap"
                except Exception:
                    reason = "claim refused"
                outcomes[iid] = SendOutcome(iid, symbol, False, None, reason)
                continue
            try:
                result = place(order)
            except Exception as exc:  # the call may have reached the broker
                result = SubmitResult(
                    SubmitStatus.UNCERTAIN, None, f"{type(exc).__name__}: {exc}"[:200]
                )
            if not isinstance(result, SubmitResult):
                result = SubmitResult(SubmitStatus.UNCERTAIN, None, "unrecognised broker reply")
            elif result.status is SubmitStatus.SUBMITTED and not result.broker_order_id:
                result = SubmitResult(SubmitStatus.UNCERTAIN, None, "submitted without an id")
            note = ""
            try:
                self.claims.append_result(iid, result, self.clock())
            except Exception as exc:  # the claim stands, so it is still never resent
                note = f"result not recorded: {exc}"
                stopped = f"claim result write failed: {type(exc).__name__}: {exc}"[:200]
                storage_cause = exc
            outcomes[iid] = SendOutcome(iid, symbol, True, result, note)
        if storage_cause is not None and raise_on_storage_error:
            raise ClaimStorageError(stopped, outcomes=outcomes) from storage_cause
        return outcomes


__all__ = [
    "CONCENTRATION_CEILING",
    "Decision",
    "OrderGate",
    "Plan",
    "Pricing",
    "RiskLimits",
    "SendOutcome",
    "intent_id",
]

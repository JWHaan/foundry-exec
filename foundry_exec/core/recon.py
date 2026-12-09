"""Fail-closed ledger-versus-broker reconciliation guard.

Stdlib only (Python 3.11+). Drop this file into any trading project, or import it as
``foundry_exec.core.recon``.

The guard compares what your own append-only ledger says the account should hold with
what the broker reports, and returns one of three verdicts:

``CLEAN``
    Positions, orders and cash all agree (cash within cent rounding).
``SUSPEND``
    Anything does not agree. Stop opening new risk until a human reconciles.
``KILL``
    The broker holds an order your ledger never authorised. Halt everything.

Two narrow cases are explained automatically, and each produces a ``CashAdjustment``
the caller must append to its ledger before trusting the ``CLEAN`` verdict:

* **Trade fees.** Paper order rows carry no fee field. A cash shortfall is booked as a
  fee only when cash is the sole break, newly filled orders exist with no fee yet, and
  the shortfall is within ``max(fee_floor, fee_rate * notional)`` per fill.
* **Non-trade financing** (short interest, margin interest, credits). Booked only when
  cash is the sole break, no order shows a new fill, no financing is recorded for the
  ET date yet, and ``|delta| <= financing_floor + short notional * rate cap * days / 365``.

Everything else stays a break. The guard never widens the general cash tolerance.

Submission claims are bound to their own trading session for good: once the claim's
session has closed, an intraday claim with no broker order can no longer fill, so it is
not a missing fill in any later session's check. (Foundry incident 2026-11-27: four
broker-refused claims from 11-24 were re-raised by the 11-27 pre-market guard because
the rule looked at the reconciling run's session instead of the claim's.)
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

CLAIM_GRACE = timedelta(minutes=10)
CENT_ROUNDING_BASE = 0.02
CENT_ROUNDING_PER_FILL = 0.005
QUANTITY_TOLERANCE = 1e-9
FEE_FLOOR = 5.0
FEE_RATE = 0.005
FINANCING_RATE_CAP = 0.10
FINANCING_FLOOR = 0.50


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderState(StrEnum):
    WORKING = "working"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class BreakType(StrEnum):
    POSITION_MISMATCH = "position_mismatch"
    CASH_MISMATCH = "cash_mismatch"
    FILL_MISSING = "fill_missing"
    ORDER_ORPHAN = "order_orphan"
    UNMATCHED_BROKER_ORDER = "unmatched_broker_order"


class Verdict(StrEnum):
    CLEAN = "clean"
    SUSPEND = "suspend"
    KILL = "kill"


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


# ----------------------------------------------------------------------------- records


@dataclass(frozen=True, slots=True)
class Position:
    symbol: str
    quantity: float  # signed: negative is short
    price: float = 0.0  # broker mark; only used for short notional


@dataclass(frozen=True, slots=True)
class Claim:
    """A submission claim, written durably *before* the order is sent to the broker."""

    intent_id: str
    symbol: str
    side: Side
    quantity: float
    session: date  # the trading session the order was placed for
    claimed_at: datetime

    def __post_init__(self) -> None:
        _aware(self.claimed_at, "claimed_at")
        if self.quantity <= 0:
            raise ValueError("claim quantity must be positive")


@dataclass(frozen=True, slots=True)
class BrokerOrder:
    order_id: str
    text: str  # the intent id the order was placed with; "" when absent
    symbol: str
    side: Side
    quantity: float
    filled_quantity: float = 0.0  # cumulative
    avg_fill_price: float | None = None
    state: OrderState = OrderState.WORKING


@dataclass(frozen=True, slots=True)
class Fill:
    """The ledger's stored cumulative fill for one broker order."""

    order_id: str
    intent_id: str
    quantity: float  # cumulative
    notional: float  # cumulative, positive
    observed_at: datetime

    def __post_init__(self) -> None:
        _aware(self.observed_at, "observed_at")


@dataclass(frozen=True, slots=True)
class CashAdjustment:
    """A recorded non-order cash movement. ``amount > 0`` is a charge (cash goes down)."""

    kind: str  # "fee" or "financing"
    key: str  # unique per adjustment; a second, different amount under one key conflicts
    amount: float
    observed_at: datetime
    detail: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in ("fee", "financing"):
            raise ValueError("kind must be 'fee' or 'financing'")
        if self.amount == 0:
            raise ValueError("an adjustment must move cash")
        _aware(self.observed_at, "observed_at")


class LedgerConflictError(ValueError):
    """An adjustment with this key is already recorded with a different amount."""


@dataclass(frozen=True, slots=True)
class LedgerState:
    """What the ledger says: a baseline snapshot plus every event recorded after it."""

    account: str
    baseline_positions: tuple[Position, ...]
    baseline_cash: float
    baseline_at: datetime
    claims: tuple[Claim, ...] = ()
    fills: tuple[Fill, ...] = ()
    adjustments: tuple[CashAdjustment, ...] = ()
    rejected_intents: frozenset[str] = frozenset()  # claims the broker definitively refused

    def __post_init__(self) -> None:
        _aware(self.baseline_at, "baseline_at")

    def with_adjustment(self, item: CashAdjustment) -> LedgerState:
        """Append ``item``. Re-recording the same amount is a no-op; a different one conflicts."""

        for existing in self.adjustments:
            if existing.key == item.key:
                if round(existing.amount, 6) == round(item.amount, 6):
                    return self
                raise LedgerConflictError(f"{item.key} already recorded as {existing.amount}")
        return replace(self, adjustments=(*self.adjustments, item))


@dataclass(frozen=True, slots=True)
class BrokerState:
    account: str
    positions: tuple[Position, ...]
    orders: tuple[BrokerOrder, ...]  # this session's orders
    cash: float  # economic cash; for Moomoo: total_asset - long_mv - short_mv
    observed_at: datetime

    def __post_init__(self) -> None:
        _aware(self.observed_at, "observed_at")


@dataclass(frozen=True, slots=True)
class SessionCalendar:
    """Regular-session closes by date. A date not listed counts as closed once it has passed."""

    closes: Mapping[date, time]
    tz: ZoneInfo = ET

    def is_closed(self, session: date, now: datetime) -> bool:
        local = _aware(now, "now").astimezone(self.tz)
        close = self.closes.get(session)
        if close is None:
            return local.date() > session
        return local >= datetime.combine(session, close, self.tz)


# ------------------------------------------------------------------------------ result


@dataclass(frozen=True, slots=True)
class Break:
    type: BreakType
    detail: str
    symbol: str | None = None


@dataclass(frozen=True, slots=True)
class Reconciliation:
    breaks: tuple[Break, ...]
    unmatched_orders: tuple[str, ...]
    projected_cash: float
    broker_cash: float
    fill_count: int

    @property
    def clean(self) -> bool:
        return not self.breaks

    @property
    def verdict(self) -> Verdict:
        if self.unmatched_orders:
            return Verdict.KILL
        return Verdict.CLEAN if self.clean else Verdict.SUSPEND


def cash_rounding_allowance(fill_count: int) -> float:
    return CENT_ROUNDING_BASE + CENT_ROUNDING_PER_FILL * fill_count


def _sign(side: Side) -> float:
    return 1.0 if side is Side.BUY else -1.0


def reconcile(
    ledger: LedgerState,
    broker: BrokerState,
    now: datetime,
    *,
    calendar: SessionCalendar,
    claim_grace: timedelta = CLAIM_GRACE,
) -> Reconciliation:
    """Compare ledger and broker. Pure: records nothing."""

    _aware(now, "now")
    if ledger.account != broker.account:
        raise ValueError("ledger and broker accounts differ")
    claims: dict[str, Claim] = {}
    for claim in ledger.claims:
        if claim.intent_id in claims:
            raise ValueError(f"duplicate claim {claim.intent_id}")
        claims[claim.intent_id] = claim
    stored: dict[str, Fill] = {}
    for fill in ledger.fills:
        if fill.order_id in stored:
            raise ValueError(f"duplicate stored fill for order {fill.order_id}")
        stored[fill.order_id] = fill

    breaks: list[Break] = []
    unmatched: list[str] = []
    matched: set[str] = set()
    used_orders: set[str] = set()
    contributions: list[tuple[str, float, float]] = []  # symbol, signed qty, signed cash

    for order in broker.orders:
        claim = claims.get(order.text) if order.text else None
        if claim is None:
            unmatched.append(order.order_id)
            breaks.append(
                Break(
                    BreakType.UNMATCHED_BROKER_ORDER,
                    f"broker order {order.order_id} has no claimed intent",
                    order.symbol,
                )
            )
            continue
        problem = None
        if claim.intent_id in matched:
            problem = f"several broker orders for intent {claim.intent_id}"
        elif order.order_id in used_orders:
            problem = f"duplicate broker order id {order.order_id}"
        elif (order.symbol, order.side) != (claim.symbol, claim.side):
            problem = f"order {order.order_id} does not match its claim's symbol/side"
        elif abs(order.quantity - claim.quantity) > QUANTITY_TOLERANCE:
            problem = f"order {order.order_id} quantity differs from its claim"
        elif order.filled_quantity > order.quantity + QUANTITY_TOLERANCE:
            problem = f"order {order.order_id} filled more than its quantity"
        elif order.filled_quantity > 0 and not order.avg_fill_price:
            problem = f"order {order.order_id} reports a fill without a price"
        elif order.state is OrderState.WORKING and calendar.is_closed(claim.session, now):
            problem = f"intraday order {order.order_id} still working after its session closed"
        if problem is not None:
            breaks.append(Break(BreakType.ORDER_ORPHAN, problem, order.symbol))
            continue
        matched.add(claim.intent_id)
        used_orders.add(order.order_id)
        prior = stored.get(order.order_id)
        if prior is not None and prior.quantity > order.filled_quantity + QUANTITY_TOLERANCE:
            breaks.append(
                Break(
                    BreakType.ORDER_ORPHAN,
                    f"order {order.order_id} fill went backwards ({prior.quantity} stored)",
                    order.symbol,
                )
            )
            continue
        if order.filled_quantity > 0:
            sign = _sign(order.side)
            notional = order.filled_quantity * float(order.avg_fill_price or 0.0)
            contributions.append((order.symbol, sign * order.filled_quantity, -sign * notional))

    # Fills stored from earlier sessions: their orders are no longer in today's list.
    for order_id, fill in stored.items():
        if order_id in used_orders:
            continue
        claim = claims.get(fill.intent_id)
        if claim is None:
            breaks.append(
                Break(BreakType.ORDER_ORPHAN, f"stored fill {order_id} has no claimed intent")
            )
            continue
        if fill.quantity > claim.quantity + QUANTITY_TOLERANCE:
            breaks.append(
                Break(BreakType.ORDER_ORPHAN, f"stored fill {order_id} exceeds its claim")
            )
            continue
        matched.add(claim.intent_id)
        sign = _sign(claim.side)
        contributions.append((claim.symbol, sign * fill.quantity, -sign * fill.notional))

    for claim in claims.values():
        if claim.intent_id in matched or claim.intent_id in ledger.rejected_intents:
            continue
        # A claim belongs to its own session for good. After that session's close an
        # intraday claim with no broker order can no longer fill, so it is not missing.
        if calendar.is_closed(claim.session, now):
            continue
        if now - claim.claimed_at >= claim_grace:
            breaks.append(
                Break(
                    BreakType.FILL_MISSING,
                    f"claimed intent {claim.intent_id} absent from broker orders",
                    claim.symbol,
                )
            )

    expected: dict[str, float] = {}
    for position in ledger.baseline_positions:
        expected[position.symbol] = expected.get(position.symbol, 0.0) + position.quantity
    projected_cash = ledger.baseline_cash - sum(a.amount for a in ledger.adjustments)
    for symbol, quantity, cash in contributions:
        expected[symbol] = expected.get(symbol, 0.0) + quantity
        projected_cash += cash
    actual: dict[str, float] = {}
    for position in broker.positions:
        actual[position.symbol] = actual.get(position.symbol, 0.0) + position.quantity
    for symbol in sorted(set(expected) | set(actual)):
        want, have = expected.get(symbol, 0.0), actual.get(symbol, 0.0)
        if abs(want - have) > QUANTITY_TOLERANCE:
            breaks.append(
                Break(
                    BreakType.POSITION_MISMATCH,
                    f"ledger projects {want} shares, broker reports {have}",
                    symbol,
                )
            )
    if abs(projected_cash - broker.cash) > cash_rounding_allowance(len(contributions)):
        breaks.append(
            Break(
                BreakType.CASH_MISMATCH,
                f"ledger projects cash {projected_cash:.6f}, broker reports {broker.cash:.6f}",
            )
        )
    breaks.sort(key=lambda b: (b.type.value, b.symbol or "", b.detail))
    return Reconciliation(
        breaks=tuple(breaks),
        unmatched_orders=tuple(sorted(set(unmatched))),
        projected_cash=projected_cash,
        broker_cash=broker.cash,
        fill_count=len(contributions),
    )


# ------------------------------------------------------------------- cash explanations


def _only_cash_break(recon: Reconciliation) -> bool:
    return bool(recon.breaks) and {b.type for b in recon.breaks} == {BreakType.CASH_MISMATCH}


def short_notional(broker: BrokerState) -> float:
    return sum(abs(p.quantity) * p.price for p in broker.positions if p.quantity < 0)


def financing_cap(notional: float, days: int, *, rate_cap: float, floor: float) -> float:
    return floor + notional * rate_cap * days / 365


def infer_fee(
    ledger: LedgerState,
    broker: BrokerState,
    recon: Reconciliation,
    *,
    fee_floor: float = FEE_FLOOR,
    fee_rate: float = FEE_RATE,
) -> CashAdjustment | None:
    """A fee explaining a cash *shortfall* from newly filled orders, or None."""

    if not _only_cash_break(recon) or recon.unmatched_orders:
        return None
    shortfall = recon.projected_cash - broker.cash
    if shortfall <= cash_rounding_allowance(recon.fill_count):
        return None
    covered: dict[str, tuple[float, float]] = {}  # order id -> (quantity, notional) paid for
    for item in ledger.adjustments:
        if item.kind != "fee":
            continue
        for order_id, quantity, notional in item.detail.get("covers", ()):  # type: ignore[union-attr]
            if quantity > covered.get(order_id, (0.0, 0.0))[0]:
                covered[order_id] = (quantity, notional)
    claimed = {claim.intent_id for claim in ledger.claims}
    covers: list[tuple[str, float, float]] = []
    cap = 0.0
    for order in broker.orders:
        if order.text not in claimed or order.filled_quantity <= 0 or not order.avg_fill_price:
            continue
        notional = order.filled_quantity * order.avg_fill_price
        paid_qty, paid_notional = covered.get(order.order_id, (0.0, 0.0))
        if order.filled_quantity <= paid_qty + QUANTITY_TOLERANCE:
            continue
        covers.append((order.order_id, order.filled_quantity, notional))
        cap += max(fee_floor, fee_rate * max(notional - paid_notional, 0.0))
    if not covers or shortfall > cap:
        return None
    digest = hashlib.sha256(json.dumps(covers, sort_keys=True).encode()).hexdigest()[:16]
    return CashAdjustment(
        kind="fee",
        key=f"fee:{digest}",
        amount=round(shortfall, 6),
        observed_at=broker.observed_at,
        detail={"covers": tuple(covers)},
    )


def _last_cash_event(ledger: LedgerState) -> datetime:
    stamps = [ledger.baseline_at]
    stamps += [fill.observed_at for fill in ledger.fills]
    stamps += [item.observed_at for item in ledger.adjustments]
    return max(stamps)


def infer_financing(
    ledger: LedgerState,
    broker: BrokerState,
    recon: Reconciliation,
    now: datetime,
    *,
    rate_cap: float = FINANCING_RATE_CAP,
    floor: float = FINANCING_FLOOR,
    tz: ZoneInfo = ET,
) -> CashAdjustment | None:
    """A non-trade adjustment explaining the cash break, or None. Charges and credits."""

    if not _only_cash_break(recon) or recon.unmatched_orders:
        return None
    stored = {fill.order_id: fill.quantity for fill in ledger.fills}
    for order in broker.orders:
        if order.filled_quantity > stored.get(order.order_id, 0.0) + QUANTITY_TOLERANCE:
            return None  # a new fill: trade costs belong to infer_fee
    today = _aware(now, "now").astimezone(tz).date()
    key = f"financing:{today.isoformat()}"
    if any(item.key == key for item in ledger.adjustments):
        return None  # one adjustment per date; a second drift stays a break
    delta = recon.projected_cash - broker.cash
    if abs(delta) <= cash_rounding_allowance(recon.fill_count):
        return None
    days = max(1, (today - _last_cash_event(ledger).astimezone(tz).date()).days)
    notional = short_notional(broker)
    cap = financing_cap(notional, days, rate_cap=rate_cap, floor=floor)
    if abs(delta) > cap:
        return None
    return CashAdjustment(
        kind="financing",
        key=key,
        amount=round(delta, 6),
        observed_at=broker.observed_at,
        detail={"short_notional": round(notional, 2), "days": days, "cap": round(cap, 6)},
    )


# ------------------------------------------------------------------------------- guard


@dataclass(frozen=True, slots=True)
class GuardResult:
    verdict: Verdict
    reconciliation: Reconciliation
    #: Append these to your ledger (append-only, keyed) *before* acting on CLEAN.
    adjustments: tuple[CashAdjustment, ...] = ()


@dataclass(frozen=True, slots=True)
class ReconGuard:
    calendar: SessionCalendar
    claim_grace: timedelta = CLAIM_GRACE
    fee_floor: float = FEE_FLOOR
    fee_rate: float = FEE_RATE
    financing_rate_cap: float = FINANCING_RATE_CAP
    financing_floor: float = FINANCING_FLOOR

    def reconcile(self, ledger: LedgerState, broker: BrokerState, now: datetime) -> Reconciliation:
        return reconcile(ledger, broker, now, calendar=self.calendar, claim_grace=self.claim_grace)

    def check(self, ledger: LedgerState, broker: BrokerState, now: datetime) -> GuardResult:
        """Reconcile, explain a lone cash break if the narrow rules allow, and decide."""

        recon = self.reconcile(ledger, broker, now)
        if recon.clean or recon.unmatched_orders or not _only_cash_break(recon):
            return GuardResult(recon.verdict, recon)
        candidates = (
            infer_fee(ledger, broker, recon, fee_floor=self.fee_floor, fee_rate=self.fee_rate),
            infer_financing(
                ledger,
                broker,
                recon,
                now,
                rate_cap=self.financing_rate_cap,
                floor=self.financing_floor,
                tz=self.calendar.tz,
            ),
        )
        for adjustment in candidates:
            if adjustment is None:
                continue
            try:
                adjusted = ledger.with_adjustment(adjustment)
            except LedgerConflictError:
                continue
            again = self.reconcile(adjusted, broker, now)
            if again.clean:
                return GuardResult(Verdict.CLEAN, again, (adjustment,))
        return GuardResult(recon.verdict, recon)


def explain(result: GuardResult | Reconciliation) -> str:
    """A short human-readable summary for logs and alerts."""

    recon = result.reconciliation if isinstance(result, GuardResult) else result
    verdict = result.verdict
    lines = [f"verdict={verdict.value} breaks={len(recon.breaks)}"]
    lines += [f"  {b.type.value} {b.symbol or ''} {b.detail}".rstrip() for b in recon.breaks]
    if isinstance(result, GuardResult):
        lines += [f"  recorded {a.kind} {a.key} amount={a.amount}" for a in result.adjustments]
    return "\n".join(lines)


__all__: Sequence[str] = [
    "CLAIM_GRACE",
    "ET",
    "Break",
    "BreakType",
    "BrokerOrder",
    "BrokerState",
    "CashAdjustment",
    "Claim",
    "Fill",
    "GuardResult",
    "LedgerConflictError",
    "LedgerState",
    "OrderState",
    "Position",
    "ReconGuard",
    "Reconciliation",
    "SessionCalendar",
    "Side",
    "Verdict",
    "cash_rounding_allowance",
    "explain",
    "financing_cap",
    "infer_fee",
    "infer_financing",
    "reconcile",
    "short_notional",
]

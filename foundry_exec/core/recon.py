"""Fail-closed reconciliation: the engine's own ledger against one broker snapshot.

The guard compares what the append-only ledger says the account should hold (a
baseline, plus fills of orders it claimed, minus recorded cash adjustments) with what
the broker reports, and returns one of three verdicts:

``CLEAN``    positions, orders and cash all agree (cash within cent rounding).
``SUSPEND``  anything does not agree. No new risk until a human reconciles and resumes.
``KILL``     the broker holds an order whose client tag is no claim of ours. Halt.

Cash tolerance is cent rounding only (``cash_rounding_allowance``). It is a constant:
no argument, field or setting can widen it. The per-fill part counts only fills no
earlier CLEAN reconciliation has checked: each CLEAN result records a ``rounding``
checkpoint covering the fills it saw (with the residual it accepted, often zero), so
the rounding of old fills is fixed once and never forgiven again. The tolerance does
not grow with the account's lifetime fill count.

Two narrow cash explanations exist, and each yields a ``CashAdjustment`` the caller
records before trusting CLEAN. Both apply only when cash is the *only* break:

* **Fees** (``infer_fee``): paper order rows carry no fee field. A shortfall is booked as
  a fee when newly filled orders exist and it is within
  ``max(FEE_FLOOR, FEE_RATE * newly filled notional)`` per order.
* **Financing** (``infer_financing``): short interest and similar non-trade movements,
  charges or credits. Only with no new fill, at most one per calendar date (the same
  amount re-observed is a no-op, a different amount stays a break), and only within
  ``FINANCING_FLOOR + short notional * FINANCING_RATE_CAP * days / 365``.

Claims are scoped to their own session for good (incident 2026-11-27). Whether an
absent claim is "after the close" is decided from the claim's session, never from the
date of the reconciling run: once that session has closed, an intraday claim with no
broker order can no longer fill, so it is not a missing fill in any later check.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final
from zoneinfo import ZoneInfo

from foundry_exec.core.calendar import SessionCalendar
from foundry_exec.core.claims import ClaimRecord
from foundry_exec.core.status import is_open
from foundry_exec.core.types import (
    ZERO,
    BrokerOrder,
    BrokerSnapshot,
    Position,
    require_aware,
    to_decimal,
)

#: How long a claim may be absent from the broker's order list, within its session.
CLAIM_GRACE: Final = timedelta(minutes=10)
#: Cash tolerance: cent rounding only. Constants, never configuration.
CENT_ROUNDING_BASE: Final = Decimal("0.02")
CENT_ROUNDING_PER_FILL: Final = Decimal("0.005")
QUANTITY_TOLERANCE: Final = Decimal("0.000000001")
#: Fee cap per newly filled order: max(FEE_FLOOR, FEE_RATE x newly filled notional).
FEE_FLOOR: Final = Decimal("5")
FEE_RATE: Final = Decimal("0.005")
#: Financing cap: FINANCING_FLOOR + short notional x FINANCING_RATE_CAP x days / 365.
FINANCING_RATE_CAP: Final = Decimal("0.10")
FINANCING_FLOOR: Final = Decimal("0.50")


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


# ----------------------------------------------------------------------------- records


@dataclass(frozen=True, slots=True)
class Fill:
    """The ledger's stored cumulative fill for one broker order."""

    order_id: str
    intent_id: str
    quantity: Decimal  # cumulative
    notional: Decimal  # cumulative, positive
    observed_at: datetime

    def __post_init__(self) -> None:
        require_aware(self.observed_at, "observed_at")
        object.__setattr__(self, "quantity", to_decimal(self.quantity, "quantity"))
        object.__setattr__(self, "notional", to_decimal(self.notional, "notional"))


ADJUSTMENT_KINDS: Final = frozenset({"fee", "financing", "manual", "rounding"})


@dataclass(frozen=True, slots=True)
class CashAdjustment:
    """A recorded non-order cash movement. ``amount > 0`` is a charge (cash goes down).

    ``fee`` and ``financing`` are inferred by the guard within caps; ``manual`` is a
    human correction recorded with a name and a reason. ``rounding`` is a checkpoint a
    CLEAN reconciliation writes: it lists the fills it checked (``detail["covers"]``)
    and books the cent-rounding residual it accepted for them, which may be zero.
    """

    kind: str
    key: str  # unique; a second, different amount under one key conflicts
    amount: Decimal
    observed_at: datetime
    detail: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in ADJUSTMENT_KINDS:
            raise ValueError(f"kind must be one of {sorted(ADJUSTMENT_KINDS)}")
        object.__setattr__(self, "amount", to_decimal(self.amount, "amount"))
        if self.amount == 0 and self.kind != "rounding":
            raise ValueError("an adjustment must move cash")
        require_aware(self.observed_at, "observed_at")


class LedgerConflictError(ValueError):
    """An adjustment with this key is already recorded with a different amount."""


@dataclass(frozen=True, slots=True)
class LedgerState:
    """What the ledger says: a baseline snapshot plus every event recorded after it."""

    account_id: str
    baseline_positions: tuple[Position, ...]
    baseline_cash: Decimal
    baseline_at: datetime
    claims: tuple[ClaimRecord, ...] = ()
    fills: tuple[Fill, ...] = ()
    adjustments: tuple[CashAdjustment, ...] = ()
    rejected_intents: frozenset[str] = frozenset()  # claims the broker definitively refused

    def __post_init__(self) -> None:
        require_aware(self.baseline_at, "baseline_at")
        object.__setattr__(self, "baseline_cash", to_decimal(self.baseline_cash, "cash"))

    def with_adjustment(self, item: CashAdjustment) -> LedgerState:
        """Append ``item``. The same amount again is a no-op; a different one conflicts."""

        for existing in self.adjustments:
            if existing.key == item.key:
                if existing.amount == item.amount:
                    return self
                raise LedgerConflictError(f"{item.key} already recorded as {existing.amount}")
        return replace(self, adjustments=(*self.adjustments, item))

    def with_fills(self, fills: Sequence[Fill]) -> LedgerState:
        """The ledger with ``fills`` stored (a fill replaces a smaller one per order)."""

        stored = {f.order_id: f for f in self.fills}
        for fill in fills:
            prior = stored.get(fill.order_id)
            if prior is None or fill.quantity >= prior.quantity:
                stored[fill.order_id] = fill
        return replace(self, fills=tuple(stored.values()))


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
    projected_cash: Decimal
    broker_cash: Decimal
    fill_count: int
    #: Cumulative fills of claimed, consistent broker orders that grew since the ledger
    #: last stored them. Facts the caller should store whatever the verdict.
    new_fills: tuple[Fill, ...] = ()
    #: ``(order id, cumulative quantity)`` of every fill no rounding checkpoint covers
    #: yet. Only these earn the per-fill cent allowance.
    unchecked_fills: tuple[tuple[str, str], ...] = ()

    @property
    def allowance(self) -> Decimal:
        """The cash tolerance this comparison used: cent rounding for unchecked fills."""

        return cash_rounding_allowance(len(self.unchecked_fills))

    @property
    def clean(self) -> bool:
        return not self.breaks

    @property
    def verdict(self) -> Verdict:
        if self.unmatched_orders:
            return Verdict.KILL
        return Verdict.CLEAN if self.clean else Verdict.SUSPEND


def cash_rounding_allowance(fill_count: int) -> Decimal:
    """Cent rounding: two cents plus half a cent per fill not yet checked by a CLEAN
    reconciliation. Nothing else is forgiven."""

    return CENT_ROUNDING_BASE + CENT_ROUNDING_PER_FILL * max(0, int(fill_count))


def _fill_key(order_id: str, quantity: Decimal) -> tuple[str, str]:
    return (str(order_id), format(quantity.normalize(), "f"))


def _rounding_checked(ledger: LedgerState) -> set[tuple[str, str]]:
    """``(order id, cumulative quantity)`` pairs a rounding checkpoint already covers."""

    checked: set[tuple[str, str]] = set()
    for item in ledger.adjustments:
        if item.kind != "rounding":
            continue
        covers = item.detail.get("covers", ())
        if not isinstance(covers, list | tuple):
            continue
        for entry in covers:
            if isinstance(entry, list | tuple) and len(entry) == 2:
                checked.add(_fill_key(str(entry[0]), Decimal(str(entry[1]))))
    return checked


def _order_problem(
    order: BrokerOrder, claim: ClaimRecord, calendar: SessionCalendar, now: datetime
) -> str | None:
    if (order.symbol, order.side) != (claim.symbol, claim.side):
        return f"order {order.order_id} does not match its claim's symbol/side"
    if abs(order.qty - claim.quantity) > QUANTITY_TOLERANCE:
        return f"order {order.order_id} quantity differs from its claim"
    if order.filled_qty < 0:
        return f"order {order.order_id} reports a negative fill"
    if order.filled_qty > order.qty + QUANTITY_TOLERANCE:
        return f"order {order.order_id} filled more than its quantity"
    if order.filled_qty > 0 and (order.avg_fill_price is None or order.avg_fill_price <= 0):
        return f"order {order.order_id} reports a fill without a price"
    if is_open(order.state) and calendar.is_closed(claim.session, now):
        # WORKING, PARTIAL and UNKNOWN_UNFILLED all may still trade: an intraday order
        # in any of them after its own session closed is a break, never a pass.
        return (
            f"intraday order {order.order_id} still open ({order.state.value})"
            " after its session closed"
        )
    return None


def reconcile(
    ledger: LedgerState,
    snapshot: BrokerSnapshot,
    now: datetime,
    *,
    calendar: SessionCalendar,
    claim_grace: timedelta = CLAIM_GRACE,
) -> Reconciliation:
    """Compare ledger and broker. Pure: records nothing, raises only on bad inputs."""

    require_aware(now, "now")
    if ledger.account_id != snapshot.account_id:
        raise ValueError("ledger and broker accounts differ")
    claims: dict[str, ClaimRecord] = {}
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
    contributions: list[tuple[str, Decimal, Decimal]] = []  # symbol, signed qty, signed cash
    contributed: list[tuple[str, str]] = []  # (order id, cumulative qty) per contribution
    new_fills: list[Fill] = []

    for order in snapshot.orders:
        found = claims.get(order.client_tag) if order.client_tag else None
        if found is None:
            unmatched.append(order.order_id)
            breaks.append(
                Break(
                    BreakType.UNMATCHED_BROKER_ORDER,
                    f"broker order {order.order_id} has no claimed intent"
                    f" (tag {order.client_tag!r})",
                    order.symbol,
                )
            )
            continue
        claim = found
        problem: str | None
        if claim.intent_id in matched:
            problem = f"several broker orders for intent {claim.intent_id}"
        elif order.order_id in used_orders:
            problem = f"duplicate broker order id {order.order_id}"
        else:
            problem = _order_problem(order, claim, calendar, now)
        if problem is not None:
            breaks.append(Break(BreakType.ORDER_ORPHAN, problem, order.symbol))
            continue
        matched.add(claim.intent_id)
        used_orders.add(order.order_id)
        prior = stored.get(order.order_id)
        if prior is not None and prior.quantity > order.filled_qty + QUANTITY_TOLERANCE:
            breaks.append(
                Break(
                    BreakType.ORDER_ORPHAN,
                    f"order {order.order_id} fill went backwards ({prior.quantity} stored)",
                    order.symbol,
                )
            )
            continue
        if order.filled_qty > 0:
            price = order.avg_fill_price or ZERO
            notional = order.filled_qty * price
            sign = order.side.sign
            contributions.append((order.symbol, sign * order.filled_qty, -sign * notional))
            contributed.append(_fill_key(order.order_id, order.filled_qty))
            if prior is None or order.filled_qty > prior.quantity + QUANTITY_TOLERANCE:
                new_fills.append(
                    Fill(
                        order.order_id,
                        claim.intent_id,
                        order.filled_qty,
                        notional,
                        snapshot.observed_at,
                    )
                )

    # Fills stored from earlier sessions: their orders are no longer in today's list.
    for order_id, fill in stored.items():
        if order_id in used_orders:
            continue
        stored_claim = claims.get(fill.intent_id)
        if stored_claim is None:
            breaks.append(
                Break(BreakType.ORDER_ORPHAN, f"stored fill {order_id} has no claimed intent")
            )
            continue
        if fill.quantity > stored_claim.quantity + QUANTITY_TOLERANCE:
            breaks.append(
                Break(BreakType.ORDER_ORPHAN, f"stored fill {order_id} exceeds its claim")
            )
            continue
        matched.add(stored_claim.intent_id)
        sign = stored_claim.side.sign
        contributions.append((stored_claim.symbol, sign * fill.quantity, -sign * fill.notional))
        contributed.append(_fill_key(order_id, fill.quantity))

    for claim in claims.values():
        if claim.intent_id in matched or claim.intent_id in ledger.rejected_intents:
            continue
        # The claim's own session decides (incident 2026-11-27), never the run's date.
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

    expected: dict[str, Decimal] = {}
    for position in ledger.baseline_positions:
        expected[position.symbol] = expected.get(position.symbol, ZERO) + position.quantity
    projected_cash = ledger.baseline_cash - sum((a.amount for a in ledger.adjustments), ZERO)
    for symbol, quantity, cash in contributions:
        expected[symbol] = expected.get(symbol, ZERO) + quantity
        projected_cash += cash
    actual: dict[str, Decimal] = {}
    for position in snapshot.positions:
        actual[position.symbol] = actual.get(position.symbol, ZERO) + position.quantity
    for symbol in sorted(set(expected) | set(actual)):
        want, have = expected.get(symbol, ZERO), actual.get(symbol, ZERO)
        if abs(want - have) > QUANTITY_TOLERANCE:
            breaks.append(
                Break(
                    BreakType.POSITION_MISMATCH,
                    f"ledger projects {want} shares, broker reports {have}",
                    symbol,
                )
            )
    checked = _rounding_checked(ledger)
    unchecked = tuple(sorted(key for key in contributed if key not in checked))
    if abs(projected_cash - snapshot.cash) > cash_rounding_allowance(len(unchecked)):
        breaks.append(
            Break(
                BreakType.CASH_MISMATCH,
                f"ledger projects cash {projected_cash}, broker reports {snapshot.cash}",
            )
        )
    breaks.sort(key=lambda b: (b.type.value, b.symbol or "", b.detail))
    return Reconciliation(
        breaks=tuple(breaks),
        unmatched_orders=tuple(sorted(set(unmatched))),
        projected_cash=projected_cash,
        broker_cash=snapshot.cash,
        fill_count=len(contributions),
        new_fills=tuple(new_fills),
        unchecked_fills=unchecked,
    )


# ------------------------------------------------------------------- cash explanations


def _only_cash_break(recon: Reconciliation) -> bool:
    return bool(recon.breaks) and {b.type for b in recon.breaks} == {BreakType.CASH_MISMATCH}


def short_notional(snapshot: BrokerSnapshot) -> Decimal:
    return sum((abs(p.quantity) * p.price for p in snapshot.positions if p.quantity < 0), ZERO)


def financing_cap(notional: Decimal, days: int) -> Decimal:
    """The largest financing movement explainable over ``days`` on ``notional`` short."""

    return FINANCING_FLOOR + to_decimal(notional) * FINANCING_RATE_CAP * days / 365


def fee_cap(newly_filled_notional: Decimal) -> Decimal:
    """The largest fee explainable for one order's newly filled notional."""

    return max(FEE_FLOOR, FEE_RATE * max(to_decimal(newly_filled_notional), ZERO))


def _covered(ledger: LedgerState) -> dict[str, tuple[Decimal, Decimal]]:
    """Order id -> (quantity, notional) already paid for by recorded fees."""

    covered: dict[str, tuple[Decimal, Decimal]] = {}
    for item in ledger.adjustments:
        if item.kind != "fee":
            continue
        covers = item.detail.get("covers", ())
        if not isinstance(covers, list | tuple):
            continue
        for entry in covers:
            if not isinstance(entry, list | tuple) or len(entry) != 3:
                continue
            order_id, quantity, notional = str(entry[0]), Decimal(entry[1]), Decimal(entry[2])
            if quantity > covered.get(order_id, (ZERO, ZERO))[0]:
                covered[order_id] = (quantity, notional)
    return covered


def infer_fee(
    ledger: LedgerState,
    snapshot: BrokerSnapshot,
    recon: Reconciliation,
    *,
    extra_orders: Sequence[BrokerOrder] = (),
) -> CashAdjustment | None:
    """A fee explaining a cash *shortfall* from newly filled orders, or None."""

    if not _only_cash_break(recon) or recon.unmatched_orders:
        return None
    shortfall = recon.projected_cash - snapshot.cash
    if shortfall <= recon.allowance:
        return None
    covered = _covered(ledger)
    claimed = {claim.intent_id for claim in ledger.claims}
    covers: list[tuple[str, str, str]] = []
    cap = ZERO
    seen_ids: set[str] = set()
    for order in (*snapshot.orders, *extra_orders):
        if order.order_id in seen_ids:
            continue
        seen_ids.add(order.order_id)
        if order.client_tag not in claimed or order.filled_qty <= 0:
            continue
        if order.avg_fill_price is None or order.avg_fill_price <= 0:
            continue
        notional = order.filled_qty * order.avg_fill_price
        paid_qty, paid_notional = covered.get(order.order_id, (ZERO, ZERO))
        if order.filled_qty <= paid_qty + QUANTITY_TOLERANCE:
            continue
        covers.append((order.order_id, str(order.filled_qty), str(notional)))
        cap += fee_cap(notional - paid_notional)
    if not covers or shortfall > cap:
        return None
    digest = hashlib.sha256(json.dumps(covers, sort_keys=True).encode()).hexdigest()[:16]
    return CashAdjustment(
        kind="fee",
        key=f"fee:{digest}",
        amount=shortfall,
        observed_at=snapshot.observed_at,
        detail={"covers": [list(c) for c in covers], "cap": str(cap)},
    )


def _last_cash_event(ledger: LedgerState) -> datetime:
    stamps = [ledger.baseline_at]
    stamps += [fill.observed_at for fill in ledger.fills]
    stamps += [item.observed_at for item in ledger.adjustments if item.kind != "rounding"]
    return max(stamps)


def rounding_checkpoint(snapshot: BrokerSnapshot, recon: Reconciliation) -> CashAdjustment | None:
    """For a CLEAN ``recon``: the checkpoint covering its unchecked fills, or None.

    It books the residual (``projected - broker`` cash, within cent rounding, often
    zero), so the projection matches the broker exactly afterwards and those fills
    never earn the per-fill allowance again.
    """

    if not recon.clean or not recon.unchecked_fills:
        return None
    covers = [list(key) for key in recon.unchecked_fills]
    digest = hashlib.sha256(json.dumps(covers, sort_keys=True).encode()).hexdigest()[:16]
    return CashAdjustment(
        kind="rounding",
        key=f"rounding:{digest}",
        amount=recon.projected_cash - snapshot.cash,
        observed_at=snapshot.observed_at,
        detail={"covers": covers},
    )


def infer_financing(
    ledger: LedgerState,
    snapshot: BrokerSnapshot,
    recon: Reconciliation,
    now: datetime,
    *,
    tz: ZoneInfo,
) -> CashAdjustment | None:
    """A non-trade adjustment explaining the cash break, or None. Charges and credits."""

    if not _only_cash_break(recon) or recon.unmatched_orders or recon.new_fills:
        return None  # a new fill: trade costs belong to infer_fee
    today: date = require_aware(now, "now").astimezone(tz).date()
    key = f"financing:{today.isoformat()}"
    if any(item.key == key for item in ledger.adjustments):
        return None  # one adjustment per date; a second drift stays a break
    delta = recon.projected_cash - snapshot.cash
    if abs(delta) <= recon.allowance:
        return None
    days = max(1, (today - _last_cash_event(ledger).astimezone(tz).date()).days)
    notional = short_notional(snapshot)
    cap = financing_cap(notional, days)
    if abs(delta) > cap:
        return None
    return CashAdjustment(
        kind="financing",
        key=key,
        amount=delta,
        observed_at=snapshot.observed_at,
        detail={"short_notional": str(notional), "days": days, "cap": str(cap)},
    )


# ------------------------------------------------------------------------------- guard


@dataclass(frozen=True, slots=True)
class GuardResult:
    verdict: Verdict
    reconciliation: Reconciliation
    #: Record these (append-only, keyed) *before* acting on CLEAN.
    adjustments: tuple[CashAdjustment, ...] = ()


@dataclass(frozen=True, slots=True)
class ReconGuard:
    """Reconcile, explain a lone cash break if the narrow rules allow, and decide.

    ``claim_grace`` may be shortened, never lengthened past ``CLAIM_GRACE``. There is no
    cash tolerance setting and the fee/financing caps are module constants.
    """

    calendar: SessionCalendar
    claim_grace: timedelta = CLAIM_GRACE

    def __post_init__(self) -> None:
        if not timedelta(0) <= self.claim_grace <= CLAIM_GRACE:
            raise ValueError(f"claim_grace must be within [0, {CLAIM_GRACE}]")

    def reconcile(
        self, ledger: LedgerState, snapshot: BrokerSnapshot, now: datetime
    ) -> Reconciliation:
        return reconcile(
            ledger, snapshot, now, calendar=self.calendar, claim_grace=self.claim_grace
        )

    def check(
        self,
        ledger: LedgerState,
        snapshot: BrokerSnapshot,
        now: datetime,
        *,
        extra_orders: Sequence[BrokerOrder] = (),
    ) -> GuardResult:
        """Reconcile; explain a lone cash break if allowed; on CLEAN, add the rounding
        checkpoint for the fills this check saw. Record ``adjustments`` in order."""

        recon = self.reconcile(ledger, snapshot, now)
        if recon.clean:
            return self._clean(ledger, snapshot, now, recon, ())
        if recon.unmatched_orders or not _only_cash_break(recon):
            return GuardResult(recon.verdict, recon)
        candidates = (
            infer_fee(ledger, snapshot, recon, extra_orders=extra_orders),
            infer_financing(ledger, snapshot, recon, now, tz=self.calendar.tz),
        )
        for adjustment in candidates:
            if adjustment is None:
                continue
            try:
                adjusted = ledger.with_adjustment(adjustment)
            except LedgerConflictError:
                continue
            again = self.reconcile(adjusted, snapshot, now)
            if again.clean:
                return self._clean(adjusted, snapshot, now, again, (adjustment,))
        return GuardResult(recon.verdict, recon)

    def _clean(
        self,
        ledger: LedgerState,
        snapshot: BrokerSnapshot,
        now: datetime,
        recon: Reconciliation,
        adjustments: tuple[CashAdjustment, ...],
    ) -> GuardResult:
        checkpoint = rounding_checkpoint(snapshot, recon)
        if checkpoint is None:
            return GuardResult(Verdict.CLEAN, recon, adjustments)
        try:
            settled = self.reconcile(ledger.with_adjustment(checkpoint), snapshot, now)
        except LedgerConflictError:  # these fills were checked before; nothing to add
            return GuardResult(Verdict.CLEAN, recon, adjustments)
        if not settled.clean:  # cannot happen for a clean input; fail closed if it does
            return GuardResult(Verdict.SUSPEND, settled)
        return GuardResult(Verdict.CLEAN, settled, (*adjustments, checkpoint))


def explain(result: GuardResult | Reconciliation) -> str:
    """A short human-readable summary for logs and alerts."""

    recon = result.reconciliation if isinstance(result, GuardResult) else result
    lines = [f"verdict={result.verdict.value} breaks={len(recon.breaks)}"]
    lines += [f"  {b.type.value} {b.symbol or ''} {b.detail}".rstrip() for b in recon.breaks]
    if isinstance(result, GuardResult):
        lines += [f"  recorded {a.kind} {a.key} amount={a.amount}" for a in result.adjustments]
    return "\n".join(lines)


__all__ = [
    "ADJUSTMENT_KINDS",
    "CENT_ROUNDING_BASE",
    "CENT_ROUNDING_PER_FILL",
    "CLAIM_GRACE",
    "FEE_FLOOR",
    "FEE_RATE",
    "FINANCING_FLOOR",
    "FINANCING_RATE_CAP",
    "Break",
    "BreakType",
    "CashAdjustment",
    "Fill",
    "GuardResult",
    "LedgerConflictError",
    "LedgerState",
    "ReconGuard",
    "Reconciliation",
    "Verdict",
    "cash_rounding_allowance",
    "explain",
    "fee_cap",
    "financing_cap",
    "infer_fee",
    "infer_financing",
    "reconcile",
    "rounding_checkpoint",
    "short_notional",
]

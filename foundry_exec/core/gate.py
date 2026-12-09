"""Deterministic order gate with a write-ahead claim log.

"Agents decide what. Code decides whether." Stdlib only (Python 3.11+).

The gate is the only path from agent judgment to the broker:

1. ``plan``: code sizes orders from target weights. Agents can only *remove* names
   (vetoes) or *shrink* the whole book (gross scale 1.0 / 0.5 / 0.0, or pause).
2. ``audit``: a risk agent may approve, shrink (a strictly smaller positive integer) or
   reject each order. Anything else, including a missing or malformed verdict, rejects.
3. ``risk_check``: hard limits, applied in a fixed order so the result is reproducible.
4. ``price``: a marketable limit from a fresh quote, withheld outside the price collar.
5. ``execute`` or ``confirm``: every order is *claimed* in a SQLite log (WAL mode, one
   transaction) **before** it reaches the broker. A claim is never released: a crash,
   timeout or unclear response leaves it in place, so an order is sent at most once.
   Reconcile against the broker to learn what actually happened.

``confirm`` answers per-call confirmation requests from an agent that holds the order
tool (Qoder ``always_ask``): it allows a call only when every argument equals an
approved, priced order exactly, and the claim succeeds.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path

#: The competition's single-name exposure ceiling. A configured position limit above it is
#: refused outright; the default limit is far below it.
CONCENTRATION_CEILING = 0.40
GROSS_SCALES = (1.0, 0.5, 0.0)
_CENT = Decimal("0.01")


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Status(StrEnum):
    CLAIMED = "claimed"  # written ahead; the broker call may or may not have happened
    SUBMITTED = "submitted"
    REJECTED_BY_BROKER = "rejected_by_broker"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class RiskLimits:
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
        if not 0 < self.price_collar <= 0.05 or not 0 <= self.limit_buffer_bps <= 100:
            raise ValueError("price_collar must be in (0, 0.05] and buffer in [0, 100] bps")


@dataclass(frozen=True, slots=True)
class Intent:
    intent_id: str
    session: date
    symbol: str
    side: Side
    quantity: int
    reference_price: float
    reduce_only: bool = False

    @property
    def notional(self) -> float:
        return self.quantity * self.reference_price


def intent_id(session: date, strategy: str, symbol: str, side: Side, quantity: int) -> str:
    """Stable id from the order's economics: the same order on the same day, same id."""

    canonical = json.dumps(
        [session.isoformat(), strategy, symbol, side.value, int(quantity)], separators=(",", ":")
    )
    return "intent_" + hashlib.sha256(canonical.encode()).hexdigest()[:24]


@dataclass(frozen=True, slots=True)
class Judgment:
    """What the advisory agents decided, already parsed from their submit tools."""

    vetoes: frozenset[str] = frozenset()  # researcher vetoes the PM accepted
    gross_scale: float = 1.0
    pause: bool = False


@dataclass(frozen=True, slots=True)
class Verdict:
    verdict: str  # "approve" | "shrink" | "reject"
    shrink_qty: int | None = None


@dataclass(frozen=True, slots=True)
class Quote:
    bid: float
    ask: float
    as_of: datetime


@dataclass(frozen=True, slots=True)
class PricedOrder:
    intent: Intent
    limit_price: str  # decimal string, cents

    def arguments(self, acc_id: str, market: int = 100) -> dict[str, object]:
        """The exact ``sim_trade_input_order`` arguments for this order."""

        return {
            "acc_id": acc_id,
            "market": market,
            "symbol": f"US.{self.intent.symbol}",
            "order_side": 1 if self.intent.side is Side.BUY else 2,
            "order_type": 1,  # limit
            "qty": str(self.intent.quantity),
            "price": self.limit_price,
            "order_trade_time_type": 1,  # intraday: expires at the close
            "text": self.intent.intent_id,
        }


@dataclass(frozen=True, slots=True)
class SubmitResult:
    status: Status  # SUBMITTED, REJECTED_BY_BROKER or UNCERTAIN
    broker_order_id: str | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: tuple[Intent, ...]
    rejected: Mapping[str, str] = field(default_factory=dict)  # intent id -> reason


@dataclass(frozen=True, slots=True)
class Pricing:
    orders: tuple[PricedOrder, ...]
    withheld: Mapping[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- claim log


class ClaimLog:
    """Durable, append-only submission claims in SQLite (WAL mode)."""

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS claims ("
                " intent_id TEXT PRIMARY KEY, session TEXT NOT NULL, symbol TEXT NOT NULL,"
                " side TEXT NOT NULL, quantity INTEGER NOT NULL, price TEXT NOT NULL,"
                " claimed_at TEXT NOT NULL, status TEXT NOT NULL,"
                " broker_order_id TEXT, message TEXT NOT NULL DEFAULT '')"
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, timeout=30, isolation_level=None)
        db.execute("PRAGMA busy_timeout=30000")
        return db

    def claim(self, order: PricedOrder, now: datetime, *, session_cap: int) -> str | None:
        """Claim ``order`` before sending it. None on success, else the refusal reason."""

        intent = order.intent
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")  # serialises claimers across processes
            row = db.execute(
                "SELECT 1 FROM claims WHERE intent_id = ?", (intent.intent_id,)
            ).fetchone()
            if row is not None:
                db.execute("ROLLBACK")
                return "already_claimed"
            (count,) = db.execute(
                "SELECT COUNT(*) FROM claims WHERE session = ?", (intent.session.isoformat(),)
            ).fetchone()
            if count >= session_cap:
                db.execute("ROLLBACK")
                return "session_order_cap"
            db.execute(
                "INSERT INTO claims (intent_id, session, symbol, side, quantity, price,"
                " claimed_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    intent.intent_id,
                    intent.session.isoformat(),
                    intent.symbol,
                    intent.side.value,
                    intent.quantity,
                    order.limit_price,
                    now.astimezone(UTC).isoformat(),
                    Status.CLAIMED.value,
                ),
            )
            db.execute("COMMIT")
            return None
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def record(self, intent_id: str, result: SubmitResult) -> None:
        """Record the broker's answer. Only a claimed row moves; nothing is ever reopened."""

        if result.status is Status.CLAIMED:
            raise ValueError("a result cannot return a claim to 'claimed'")
        if result.status is Status.SUBMITTED and not result.broker_order_id:
            raise ValueError("submitted requires an observed broker order id")
        with closing(self._connect()) as db:
            changed = db.execute(
                "UPDATE claims SET status = ?, broker_order_id = ?, message = ?"
                " WHERE intent_id = ? AND status = ?",
                (
                    result.status.value,
                    result.broker_order_id,
                    result.message[:200],
                    intent_id,
                    Status.CLAIMED.value,
                ),
            ).rowcount
        if changed != 1:
            raise ValueError(f"{intent_id} is not an open claim")

    def rows(self, session: date | None = None) -> list[dict[str, object]]:
        query = "SELECT * FROM claims"
        params: tuple[object, ...] = ()
        if session is not None:
            query += " WHERE session = ?"
            params = (session.isoformat(),)
        with closing(self._connect()) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(query + " ORDER BY claimed_at, intent_id", params)]


# -------------------------------------------------------------------------------- gate


def _decimal(value: object) -> Decimal | None:
    if type(value) is not str:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() and number > 0 else None


@dataclass
class OrderGate:
    limits: RiskLimits
    claims: ClaimLog
    acc_id: str
    market: int = 100
    strategy: str = "default"
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    _priced: dict[str, PricedOrder] = field(default_factory=dict, init=False, repr=False)

    # -- 1. plan ---------------------------------------------------------------------

    def plan(
        self,
        *,
        session: date,
        targets: Mapping[str, float],
        positions: Mapping[str, int],
        prices: Mapping[str, float],
        book_value: float,
        judgment: Judgment,
    ) -> tuple[Intent, ...]:
        """Orders that move ``positions`` toward ``targets`` (weights of ``book_value``).

        Agents only subtract: a veto keeps a name at its current position (no trade), a
        scale below 1 shrinks every target, a pause plans nothing. An invalid scale is
        treated as a pause.
        """

        if judgment.pause or judgment.gross_scale not in GROSS_SCALES:
            return ()
        scale = judgment.gross_scale
        intents: list[Intent] = []
        for symbol in sorted(set(targets) | set(positions)):
            current = int(positions.get(symbol, 0))
            price = prices.get(symbol)
            if price is None or not math.isfinite(price) or price <= 0:
                continue
            if symbol in judgment.vetoes:
                continue
            weight = targets.get(symbol, 0.0) * scale
            target = int(weight * book_value / price)  # truncates toward zero
            delta = target - current
            if delta == 0:
                continue
            side = Side.BUY if delta > 0 else Side.SELL
            reduce_only = abs(target) < abs(current) and target * current >= 0
            quantity = abs(delta)
            intents.append(
                Intent(
                    intent_id=intent_id(session, self.strategy, symbol, side, quantity),
                    session=session,
                    symbol=symbol,
                    side=side,
                    quantity=quantity,
                    reference_price=price,
                    reduce_only=reduce_only,
                )
            )
        return tuple(intents)

    # -- 2. audit --------------------------------------------------------------------

    @staticmethod
    def audit(
        intents: Iterable[Intent], verdicts: Mapping[str, Verdict | Mapping[str, object]]
    ) -> Decision:
        """Apply per-order verdicts. Missing, unknown or malformed verdicts reject."""

        allowed: list[Intent] = []
        rejected: dict[str, str] = {}
        for intent in intents:
            raw = verdicts.get(intent.intent_id)
            if isinstance(raw, Mapping):
                raw = Verdict(str(raw.get("verdict")), raw.get("shrink_qty"))  # type: ignore[arg-type]
            if raw is None:
                rejected[intent.intent_id] = "audit_missing"
            elif raw.verdict == "approve" and raw.shrink_qty is None:
                allowed.append(intent)
            elif raw.verdict == "reject":
                rejected[intent.intent_id] = "audit_reject"
            elif (
                raw.verdict == "shrink"
                and type(raw.shrink_qty) is int
                and 0 < raw.shrink_qty < intent.quantity
            ):
                allowed.append(replace(intent, quantity=raw.shrink_qty))
            else:
                rejected[intent.intent_id] = "audit_invalid"  # e.g. a "shrink" that grows
        return Decision(tuple(allowed), rejected)

    # -- 3. risk ---------------------------------------------------------------------

    def risk_check(
        self,
        intents: Iterable[Intent],
        *,
        positions: Mapping[str, int],
        prices: Mapping[str, float],
        book_value: float,
    ) -> Decision:
        """Hard limits at reference prices, applied in a fixed order (exits first).

        Each order is accepted only if the projected book after it stays within every
        limit, or the order strictly reduces an existing position.
        """

        if book_value <= 0:
            return Decision((), {i.intent_id: "no_book_value" for i in intents})
        limits = self.limits
        held = {s: int(q) for s, q in positions.items()}
        session_counts: dict[date, int] = {}
        turnover = 0.0
        allowed: list[Intent] = []
        rejected: dict[str, str] = {}

        def exposure(book: Mapping[str, int]) -> tuple[float, float]:
            values = [q * prices.get(s, 0.0) for s, q in book.items()]
            return sum(abs(v) for v in values) / book_value, sum(values) / book_value

        ordered = sorted(intents, key=lambda i: (not i.reduce_only, i.symbol, i.intent_id))
        for intent in ordered:
            session = intent.session
            if session not in session_counts:
                session_counts[session] = len(self.claims.rows(session))
            reason = None
            sign = 1 if intent.side is Side.BUY else -1
            after = dict(held)
            after[intent.symbol] = held.get(intent.symbol, 0) + sign * intent.quantity
            before_qty, after_qty = held.get(intent.symbol, 0), after[intent.symbol]
            reduces = abs(after_qty) < abs(before_qty) and after_qty * before_qty >= 0
            gross, net = exposure(after)
            weight = abs(after_qty) * intent.reference_price / book_value
            if intent.quantity <= 0:
                reason = "quantity"
            elif intent.reference_price < limits.min_price:
                reason = "min_price"
            elif intent.notional > limits.max_order_notional:
                reason = "max_order_notional"
            elif intent.notional < limits.min_order_notional and not reduces:
                reason = "min_order_notional"
            elif session_counts[session] >= limits.max_orders_per_session:
                reason = "session_order_cap"
            elif not reduces and weight > limits.max_position_weight:
                reason = "position_weight"
            elif not reduces and gross > limits.max_gross:
                reason = "gross_exposure"
            elif not reduces and abs(net) > limits.max_net and abs(net) > abs(exposure(held)[1]):
                reason = "net_exposure"
            elif (turnover + intent.notional) / book_value > limits.max_turnover:
                reason = "turnover"
            if reason is not None:
                rejected[intent.intent_id] = reason
                continue
            allowed.append(intent)
            held = after
            turnover += intent.notional
            session_counts[session] += 1
        return Decision(tuple(allowed), rejected)

    # -- 4. price --------------------------------------------------------------------

    def price(self, intents: Iterable[Intent], quotes: Mapping[str, Quote]) -> Pricing:
        """Marketable limits: ask + buffer to buy, bid - buffer to sell, within the collar."""

        now = self.clock()
        buffer = Decimal(self.limits.limit_buffer_bps) / Decimal(10_000)
        orders: list[PricedOrder] = []
        withheld: dict[str, str] = {}
        for intent in intents:
            quote = quotes.get(intent.symbol)
            if quote is None:
                withheld[intent.intent_id] = "no_quote"
                continue
            age = now - quote.as_of
            if age < timedelta(0) or age > self.limits.max_quote_age:
                withheld[intent.intent_id] = "stale_quote"
                continue
            if not (math.isfinite(quote.bid) and math.isfinite(quote.ask)) or not (
                0 < quote.bid <= quote.ask
            ):
                withheld[intent.intent_id] = "bad_quote"
                continue
            if intent.side is Side.BUY:
                limit = (Decimal(str(quote.ask)) * (1 + buffer)).quantize(_CENT, ROUND_CEILING)
            else:
                limit = (Decimal(str(quote.bid)) * (1 - buffer)).quantize(_CENT, ROUND_FLOOR)
            reference = Decimal(str(intent.reference_price))
            if limit <= 0 or abs(limit / reference - 1) > Decimal(str(self.limits.price_collar)):
                withheld[intent.intent_id] = "price_collar"
                continue
            order = PricedOrder(intent, format(limit, "f"))
            orders.append(order)
            self._priced[intent.intent_id] = order
        return Pricing(tuple(orders), withheld)

    # -- 5a. execute directly --------------------------------------------------------

    def execute(
        self,
        pricing: Pricing,
        submit: Callable[[dict[str, object]], SubmitResult],
    ) -> dict[str, SubmitResult | str]:
        """Claim, then call ``submit`` exactly once per order. Never retries.

        Returns intent id -> the broker result, or the refusal reason when the claim was
        refused. An exception from ``submit`` is recorded as UNCERTAIN: the order may have
        reached the broker, so only reconciliation can tell.
        """

        return self.execute_orders(
            pricing, lambda order: submit(order.arguments(self.acc_id, self.market))
        )

    def execute_orders(
        self,
        pricing: Pricing,
        place: Callable[[PricedOrder], SubmitResult],
    ) -> dict[str, SubmitResult | str]:
        """Like ``execute``, but hands ``place`` the order itself, for any broker.

        ``place`` must send the order with ``order.intent.intent_id`` as its client order
        id (or order text), so reconciliation can match the broker's order to its claim.
        """

        outcomes: dict[str, SubmitResult | str] = {}
        for order in pricing.orders:
            iid = order.intent.intent_id
            refused = self.claims.claim(
                order, self.clock(), session_cap=self.limits.max_orders_per_session
            )
            if refused is not None:
                outcomes[iid] = refused
                continue
            try:
                result = place(order)
            except Exception as exc:  # the call may have reached the broker
                result = SubmitResult(Status.UNCERTAIN, None, f"{type(exc).__name__}: {exc}")
            if result.status is Status.SUBMITTED and not result.broker_order_id:
                result = SubmitResult(Status.UNCERTAIN, None, "submitted without an order id")
            self.claims.record(iid, result)
            outcomes[iid] = result
        return outcomes

    # -- 5b. confirm an agent's tool call --------------------------------------------

    def confirm(self, tool: str, arguments: Mapping[str, object]) -> tuple[bool, str]:
        """Answer an ``always_ask`` confirmation for ``sim_trade_input_order``.

        Allows only an exact match with a priced order from ``price``, then claims it.
        """

        if tool != "sim_trade_input_order":
            return False, f"tool {tool!r} is not confirmable"
        text = arguments.get("text")
        order = self._priced.get(text) if isinstance(text, str) else None
        if order is None:
            return False, "text matches no approved, priced intent"
        expected = order.arguments(self.acc_id, self.market)
        if set(arguments) != set(expected):
            return False, "arguments must be exactly " + ", ".join(sorted(expected))
        for key, wanted in expected.items():
            got = arguments[key]
            if key in ("qty", "price"):
                same = _decimal(got) is not None and _decimal(got) == _decimal(wanted)
            else:
                same = type(got) is type(wanted) and got == wanted
            if not same:
                return False, f"{key} does not match the approved order"
        refused = self.claims.claim(
            order, self.clock(), session_cap=self.limits.max_orders_per_session
        )
        if refused is not None:
            return False, refused
        return True, "matched"


__all__: Sequence[str] = [
    "CONCENTRATION_CEILING",
    "GROSS_SCALES",
    "ClaimLog",
    "Decision",
    "Intent",
    "Judgment",
    "OrderGate",
    "PricedOrder",
    "Pricing",
    "Quote",
    "RiskLimits",
    "Side",
    "Status",
    "SubmitResult",
    "Verdict",
    "intent_id",
]

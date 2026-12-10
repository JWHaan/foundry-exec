"""Plain value types shared by every core module.

Money and broker-reported quantities are ``Decimal``; order quantities the engine
creates are whole shares (``int``). Every timestamp is timezone-aware. Constructors
accept ``int``, ``str`` or ``Decimal`` for money fields (and ``float``, converted through
its shortest ``repr`` so ``0.1`` becomes ``Decimal("0.1")``, never a binary expansion).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum

#: A clock is any zero-argument callable returning an aware ``datetime``.
Clock = Callable[[], datetime]

ZERO = Decimal(0)
CENT = Decimal("0.01")


def system_clock() -> datetime:
    """The wall clock, in UTC. Core code only reads time through an injected clock;
    this is the default one, so tests and simulations can pass their own."""

    return datetime.now(UTC)


def to_decimal(value: object, name: str = "value") -> Decimal:
    """Exact, finite ``Decimal`` from ``int``, ``str``, ``float`` or ``Decimal``.

    Raises ``ValueError`` for booleans, non-numbers and non-finite values.
    """

    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        raise ValueError(f"{name} must be a number, got {type(value).__name__}")
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got {value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"{name} must be finite")
    return ZERO if number == 0 else number


def require_aware(value: datetime, name: str) -> datetime:
    """Return ``value`` if it carries a UTC offset, else raise ``ValueError``."""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value


def _set(obj: object, name: str, value: object) -> None:
    object.__setattr__(obj, name, value)


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        """+1 for a buy, -1 for a sell."""

        return 1 if self is Side.BUY else -1


class OrderType(StrEnum):
    #: The only order type the engine sends: a marketable limit, valid for the day.
    LIMIT = "LIMIT"


class OrderState(StrEnum):
    """Where a broker order stands, as far as the engine is concerned."""

    WORKING = "working"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    #: The broker reported a status this adapter does not know, with nothing filled.
    #: Treated as still open: it blocks new orders and is never assumed cancelled.
    UNKNOWN_UNFILLED = "unknown_unfilled"


#: States that mean an order may still trade. New orders wait while any exists.
OPEN_STATES = frozenset({OrderState.WORKING, OrderState.PARTIAL, OrderState.UNKNOWN_UNFILLED})


class SubmitStatus(StrEnum):
    #: Written durably before the broker call. Never a broker result.
    CLAIMED = "claimed"
    #: The broker acknowledged the order and returned its id.
    SUBMITTED = "submitted"
    #: The broker definitively refused; no order exists.
    REJECTED_BY_BROKER = "rejected_by_broker"
    #: Anything unclear (timeout, exception, odd reply). Never retried.
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class Quote:
    """A timestamped bid/ask. ``at`` is when the broker observed it, not when we asked."""

    symbol: str
    bid: Decimal
    ask: Decimal
    at: datetime

    def __post_init__(self) -> None:
        _set(self, "bid", to_decimal(self.bid, "bid"))
        _set(self, "ask", to_decimal(self.ask, "ask"))
        require_aware(self.at, "at")

    @property
    def usable(self) -> bool:
        """Both sides positive and not crossed."""

        return ZERO < self.bid <= self.ask

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2


@dataclass(frozen=True, slots=True)
class Intent:
    """One order the engine wants to send, sized in code. Identified by ``intent_id``."""

    intent_id: str
    session: date
    symbol: str
    side: Side
    quantity: int
    reference_price: Decimal
    reduce_only: bool = False

    def __post_init__(self) -> None:
        _set(self, "reference_price", to_decimal(self.reference_price, "reference_price"))
        _set(self, "side", Side(self.side))
        if type(self.quantity) is not int:
            raise ValueError("intent quantity must be an int")

    @property
    def notional(self) -> Decimal:
        return self.quantity * self.reference_price


@dataclass(frozen=True, slots=True)
class PricedOrder:
    """An intent with its marketable limit price. What ``Broker.place`` receives."""

    intent: Intent
    limit_price: Decimal
    order_type: OrderType = OrderType.LIMIT

    def __post_init__(self) -> None:
        _set(self, "limit_price", to_decimal(self.limit_price, "limit_price"))

    @property
    def intent_id(self) -> str:
        """The tag a broker adapter must attach (client order id or order text)."""

        return self.intent.intent_id

    @property
    def symbol(self) -> str:
        return self.intent.symbol

    @property
    def side(self) -> Side:
        return self.intent.side

    @property
    def quantity(self) -> int:
        return self.intent.quantity

    @property
    def session(self) -> date:
        return self.intent.session

    @property
    def limit_text(self) -> str:
        """The limit as a plain decimal string with cents, e.g. ``"50.08"``."""

        return format(self.limit_price.quantize(CENT), "f")


@dataclass(frozen=True, slots=True)
class SubmitResult:
    """A broker's answer to ``place`` or ``cancel``."""

    status: SubmitStatus
    broker_order_id: str | None = None
    message: str = ""

    def __post_init__(self) -> None:
        _set(self, "status", SubmitStatus(self.status))
        if self.status is SubmitStatus.CLAIMED:
            raise ValueError("a broker result cannot be 'claimed'")


@dataclass(frozen=True, slots=True)
class Position:
    """A broker position. ``quantity`` is signed (negative is short); ``price`` is the
    broker's mark, used only to size short financing."""

    symbol: str
    quantity: Decimal
    price: Decimal = ZERO

    def __post_init__(self) -> None:
        _set(self, "quantity", to_decimal(self.quantity, "quantity"))
        _set(self, "price", to_decimal(self.price, "price"))


@dataclass(frozen=True, slots=True)
class BrokerOrder:
    """One order as the broker reports it.

    ``client_tag`` is the intent id the order was placed with ("" when absent).
    ``raw_status`` is the broker's own status text; ``state`` is its classification
    (see ``foundry_exec.core.status.classify_status``).
    """

    order_id: str
    client_tag: str
    symbol: str
    side: Side
    qty: Decimal
    filled_qty: Decimal
    avg_fill_price: Decimal | None
    raw_status: str
    state: OrderState

    def __post_init__(self) -> None:
        _set(self, "side", Side(self.side))
        _set(self, "qty", to_decimal(self.qty, "qty"))
        _set(self, "filled_qty", to_decimal(self.filled_qty, "filled_qty"))
        if self.avg_fill_price is not None:
            _set(self, "avg_fill_price", to_decimal(self.avg_fill_price, "avg_fill_price"))
        _set(self, "state", OrderState(self.state))
        _set(self, "client_tag", self.client_tag or "")


@dataclass(frozen=True, slots=True)
class BrokerSnapshot:
    """One consistent read of the account: cash, positions, the session's orders and
    any still-open orders created before the session."""

    account_id: str
    session: date
    observed_at: datetime
    cash: Decimal
    positions: tuple[Position, ...] = ()
    orders: tuple[BrokerOrder, ...] = ()

    def __post_init__(self) -> None:
        require_aware(self.observed_at, "observed_at")
        _set(self, "cash", to_decimal(self.cash, "cash"))
        _set(self, "positions", tuple(self.positions))
        _set(self, "orders", tuple(self.orders))

    def position(self, symbol: str) -> Decimal:
        return sum((p.quantity for p in self.positions if p.symbol == symbol), ZERO)

    def held_symbols(self) -> frozenset[str]:
        return frozenset(p.symbol for p in self.positions if p.quantity != 0)


def symbols_of(items: Iterable[str]) -> tuple[str, ...]:
    """Sorted, de-duplicated symbols."""

    return tuple(sorted(set(items)))


__all__ = [
    "CENT",
    "OPEN_STATES",
    "ZERO",
    "BrokerOrder",
    "BrokerSnapshot",
    "Clock",
    "Intent",
    "OrderState",
    "OrderType",
    "Position",
    "PricedOrder",
    "Quote",
    "Side",
    "SubmitResult",
    "SubmitStatus",
    "require_aware",
    "symbols_of",
    "system_clock",
    "to_decimal",
]

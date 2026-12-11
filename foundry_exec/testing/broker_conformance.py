"""The broker conformance suite. Every ``Broker`` adapter must pass it.

The engine's guarantees (claim before send, at most one send per intent, halt on any
unexplained difference, kill on an order nobody claimed) hold only if the adapter
reports what the broker did, sends each order once, and never turns an unclear outcome
into a definite one. These checks look for exactly those failures.

You supply a **factory**: a zero-argument callable returning a fresh ``BrokerHarness``,
which is your adapter wired to a backend you can drive (a fake server, a fake MCP
session, or a simulator). The harness exposes the adapter as ``harness.broker`` plus a
few hooks to make the backend do things an adapter cannot do by itself: fill an order,
lose a reply, refuse an order, create an order from outside, report a status code the
adapter has never seen. Every check calls the factory again, so checks never share
state.

Run it on its own::

    from foundry_exec.testing.broker_conformance import run_broker_conformance

    run_broker_conformance(make_harness)       # raises AssertionError listing failures

or one pytest test per check::

    import pytest
    from foundry_exec.testing.broker_conformance import BROKER_CHECKS

    @pytest.mark.parametrize(("name", "check"), BROKER_CHECKS, ids=[n for n, _ in BROKER_CHECKS])
    def test_my_broker(name, check):
        check(make_harness)

What is checked (each is a ``check_*`` function below):

* ``account_id`` is a non-empty string and never changes.
* ``quotes`` carry timezone-aware timestamps that are not in the future, have a usable
  bid/ask around the price the backend was set to, and omit symbols the backend cannot
  quote instead of guessing.
* ``Quote.at`` is the backend's own observation time: a quote the backend reports as ten
  minutes old stays ten minutes old (an adapter that stamps quotes with "now" would
  defeat the gate's stale-price check, and fails here).
* ``place`` tags the order with the intent id, and the next snapshot shows it by that tag.
* ``snapshot`` is one consistent read: after a fill, the position, the cash and the
  order agree with each other.
* ``snapshot`` lists the session's filled, cancelled and rejected orders, not only open
  ones, lists orders it did not place (foreign orders), and lists no orders from another
  session, except that every order created before the session and still open is listed
  too (so an unclaimed order resting from an earlier day is seen, and kills).
* ``place`` sends exactly one create request per call, including when the reply is
  lost, a server error or garbled, and never sends again afterwards.
* An unclear reply is ``UNCERTAIN`` (or an exception, which the engine records as
  ``UNCERTAIN``); the order it may have created is visible by its tag.
* A definitive refusal is ``REJECTED_BY_BROKER`` and leaves no order behind.
* A raw status string the adapter does not know never raises; the order is classified
  from its fill quantities only (decision 2026-11-21).
* ``cancel`` works on an open order, with one request.
* A failed read raises ``BrokerError``.

Passing this suite against a fake shows the adapter is faithful to the fake. It does not
show the fake is faithful to the real broker: record real replies and check the fake
against them before trading on a new adapter.
"""

from __future__ import annotations

import traceback
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Protocol

from foundry_exec.core.broker import Broker, BrokerError
from foundry_exec.core.types import (
    CENT,
    OPEN_STATES,
    BrokerOrder,
    BrokerSnapshot,
    Intent,
    OrderState,
    PricedOrder,
    Side,
    SubmitResult,
    SubmitStatus,
)

#: Shares per test order. Small, so any paper account can afford it.
ORDER_QTY = 5
#: The price the suite asks the backend to quote around in the quote check.
REFERENCE_PRICE = Decimal("100")
#: The most a single test fill may cost beyond its notional (fees), as a fraction.
FEE_ALLOWANCE = Decimal("0.01")
FEE_FLOOR = Decimal("5")


class BrokerHarness(Protocol):
    """An adapter under test plus hooks to drive its backend.

    Hooks act on the backend, never on the adapter: the adapter must see their effects
    only through its normal reads and writes.
    """

    @property
    def broker(self) -> Broker:
        """The adapter under test, already connected to the backend."""
        ...

    @property
    def session(self) -> date:
        """The backend's current trading session (orders placed now belong to it)."""
        ...

    @property
    def symbols(self) -> tuple[str, str]:
        """Two distinct symbols the backend quotes and trades."""
        ...

    @property
    def unknown_symbol(self) -> str:
        """A well-formed symbol the backend cannot quote."""
        ...

    @property
    def unclear_reply_kinds(self) -> Sequence[str]:
        """The kinds of lost or unclear placement replies ``lose_next_reply`` can
        simulate for this backend, e.g. ``("timeout", "http_500", "garbled")``.
        At least one."""
        ...

    def now(self) -> datetime:
        """The backend's clock (timezone-aware)."""
        ...

    def set_price(self, symbol: str, price: Decimal) -> None:
        """Quote ``symbol`` with a tight bid/ask around ``price``."""
        ...

    def age_quote(self, symbol: str, age: timedelta) -> None:
        """From now on the backend reports its quote for ``symbol`` as observed ``age``
        before its current time (the quote stopped updating)."""
        ...

    def fill(self, order_id: str, qty: Decimal | None = None) -> None:
        """Fill a resting order at its limit price, up to ``qty`` cumulative shares
        (default: all of it). Positions and cash move as a real fill would move them."""
        ...

    def lose_next_reply(self, kind: str, intent_id: str) -> None:
        """The next create request reaches the backend and creates the order (tagged
        ``intent_id``), but the reply the adapter receives is replaced by ``kind``."""
        ...

    def refuse_next(self, intent_id: str) -> None:
        """The backend definitively refuses the next create request; no order exists."""
        ...

    def reject(self, order_id: str) -> None:
        """The backend marks an accepted, unfilled order as rejected."""
        ...

    def foreign_order(self, symbol: str, qty: int) -> str:
        """An order this engine did not place appears (another app, a person). It rests
        unfilled. Returns its broker order id."""
        ...

    def set_unknown_status(self, order_id: str) -> None:
        """The backend reports a raw status for this order that the adapter's status
        map does not contain. Fill quantities are unchanged."""
        ...

    def fail_next_read(self) -> None:
        """The next read the adapter makes fails (server error, refusal, timeout)."""
        ...

    def place_requests(self) -> int:
        """How many create-order requests have reached the backend so far."""
        ...

    def cancel_requests(self) -> int:
        """How many cancel requests have reached the backend so far."""
        ...


HarnessFactory = Callable[[], BrokerHarness]
Check = Callable[[HarnessFactory], None]


# -- helpers ---------------------------------------------------------------------------


def _require(condition: object, message: str = "conformance check failed") -> None:
    """Explicit assertion that is never stripped by ``python -O``."""

    if not condition:
        raise AssertionError(message)


def _intent_id(check: str, n: int = 1) -> str:
    """A tag every adapter can carry: letters, digits and underscores, under 40 chars."""

    return f"conf_{check}_{n}"


def _order(
    harness: BrokerHarness, intent_id: str, symbol: str, *, marketable: bool, side: Side = Side.BUY
) -> PricedOrder:
    """A day limit order: marketable (crosses the spread, fills at once on a simulator)
    or passive (far from the touch, rests)."""

    quote = harness.broker.quotes([symbol]).get(symbol)
    if quote is None:
        raise AssertionError(f"the backend must quote {symbol} for the suite to run")
    _require(quote.usable, f"quote for {symbol} is not usable: {quote}")
    if side is Side.BUY:
        raw = quote.ask * Decimal("1.01") if marketable else quote.bid * Decimal("0.90")
        limit = raw.quantize(CENT, ROUND_UP if marketable else ROUND_DOWN)
    else:
        raw = quote.bid * Decimal("0.99") if marketable else quote.ask * Decimal("1.10")
        limit = raw.quantize(CENT, ROUND_DOWN if marketable else ROUND_UP)
    intent = Intent(intent_id, harness.session, symbol, side, ORDER_QTY, quote.mid)
    return PricedOrder(intent, limit)


def _snapshot(harness: BrokerHarness, session: date | None = None) -> BrokerSnapshot:
    snap = harness.broker.snapshot(session or harness.session)
    if not isinstance(snap, BrokerSnapshot):
        raise AssertionError(f"snapshot returned {type(snap).__name__}")
    return snap


def _tagged(snap: BrokerSnapshot, tag: str) -> list[BrokerOrder]:
    return [o for o in snap.orders if o.client_tag == tag]


def _one_tagged(snap: BrokerSnapshot, tag: str) -> BrokerOrder:
    found = _tagged(snap, tag)
    _require(len(found) == 1, f"expected exactly one order tagged {tag!r}, found {len(found)}")
    return found[0]


def _place(harness: BrokerHarness, order: PricedOrder) -> SubmitResult:
    result = harness.broker.place(order)
    if not isinstance(result, SubmitResult):
        raise AssertionError(f"place returned {type(result).__name__}")
    return result


def _submitted(harness: BrokerHarness, order: PricedOrder) -> SubmitResult:
    result = _place(harness, order)
    _require(result.status is SubmitStatus.SUBMITTED, f"expected SUBMITTED, got {result}")
    _require(result.broker_order_id, "a SUBMITTED result must carry the broker order id")
    return result


def _aware(value: datetime) -> bool:
    return value.tzinfo is not None and value.utcoffset() is not None


# -- checks ----------------------------------------------------------------------------


def check_account_id_is_stable_and_non_empty(factory: HarnessFactory) -> None:
    harness = factory()
    first = harness.broker.account_id
    _require(isinstance(first, str) and first.strip(), "account_id must be a non-empty string")
    snap = _snapshot(harness)
    _require(snap.account_id == first, "snapshot.account_id must equal broker.account_id")
    _snapshot(harness)
    _require(harness.broker.account_id == first, "account_id changed between reads")


def check_quotes_are_timestamped_and_omit_unknown_symbols(factory: HarnessFactory) -> None:
    harness = factory()
    known, other = harness.symbols
    harness.set_price(known, REFERENCE_PRICE)
    wanted = [known, other, harness.unknown_symbol]
    quotes = harness.broker.quotes(wanted)
    _require(set(quotes) <= set(wanted), f"quotes returned symbols nobody asked for: {set(quotes)}")
    _require(harness.unknown_symbol not in quotes, "an unquotable symbol must be omitted")
    _require(known in quotes and other in quotes, "quotable symbols must be returned")
    for symbol, quote in quotes.items():
        _require(quote.symbol == symbol, f"quote keyed {symbol} is for {quote.symbol}")
        _require(_aware(quote.at), "Quote.at must be timezone-aware")
        _require(quote.at <= harness.now() + timedelta(seconds=1), "Quote.at is in the future")
        _require(quote.usable, f"quote for {symbol} must have 0 < bid <= ask: {quote}")
    quote = quotes[known]
    _require(quote.bid <= REFERENCE_PRICE <= quote.ask, f"quote {quote} is not around the price")
    _require(not dict(harness.broker.quotes([])), "quotes([]) must be empty")


def check_quote_time_is_the_brokers_own(factory: HarnessFactory) -> None:
    harness = factory()
    known, other = harness.symbols
    age = timedelta(minutes=10)
    harness.age_quote(known, age)
    quotes = harness.broker.quotes([known, other])
    _require(known in quotes and other in quotes, "both symbols must still be quoted")
    expected = harness.now() - age
    stamped = quotes[known].at
    _require(
        abs(stamped - expected) <= timedelta(seconds=1),
        f"Quote.at must be the backend's observation time {expected.isoformat()}, "
        f"got {stamped.isoformat()}: a stale quote must stay stale",
    )
    fresh = quotes[other].at
    _require(
        abs(fresh - harness.now()) <= timedelta(seconds=1),
        f"an up-to-date quote is stamped {fresh.isoformat()}, not around now",
    )


def check_place_tags_the_order_and_it_is_visible_by_tag(factory: HarnessFactory) -> None:
    harness = factory()
    symbol = harness.symbols[0]
    iid = _intent_id("tag")
    order = _order(harness, iid, symbol, marketable=False)
    result = _submitted(harness, order)
    found = _one_tagged(_snapshot(harness), iid)
    _require(found.order_id == result.broker_order_id, "snapshot order id differs from place()")
    _require(found.symbol == symbol and found.side is Side.BUY, f"wrong order reported: {found}")
    _require(found.qty == ORDER_QTY, f"order quantity {found.qty} != {ORDER_QTY}")
    _require(found.filled_qty == 0 and found.state in OPEN_STATES, f"should rest: {found}")


def check_snapshot_is_one_consistent_read(factory: HarnessFactory) -> None:
    harness = factory()
    symbol = harness.symbols[0]
    before = _snapshot(harness)
    _require(_aware(before.observed_at), "observed_at must be timezone-aware")
    _require(before.session == harness.session, "snapshot.session must be the session asked for")

    # A fill on placement (marketable order).
    iid = _intent_id("consistent", 1)
    _submitted(harness, _order(harness, iid, symbol, marketable=True))
    after = _snapshot(harness)
    order = _one_tagged(after, iid)
    _require(order.state is OrderState.FILLED, f"marketable order should be filled: {order}")
    _assert_fill_consistent(before, after, order, symbol)

    # A fill of a resting order, driven by the backend.
    iid2 = _intent_id("consistent", 2)
    placed = _submitted(harness, _order(harness, iid2, symbol, marketable=False))
    middle = _snapshot(harness)
    _require(middle.cash == after.cash, "a resting order must not move cash")
    _require(middle.position(symbol) == after.position(symbol), "a resting order moved a position")
    harness.fill(str(placed.broker_order_id))
    last = _snapshot(harness)
    order2 = _one_tagged(last, iid2)
    _require(order2.state is OrderState.FILLED, f"filled order reported as {order2.state}")
    _assert_fill_consistent(middle, last, order2, symbol)


def _assert_fill_consistent(
    before: BrokerSnapshot, after: BrokerSnapshot, order: BrokerOrder, symbol: str
) -> None:
    _require(order.filled_qty == ORDER_QTY, f"filled_qty {order.filled_qty} != {ORDER_QTY}")
    if order.avg_fill_price is None or order.avg_fill_price <= 0:
        raise AssertionError("fill needs a price")
    moved = after.position(symbol) - before.position(symbol)
    _require(moved == order.filled_qty, f"position moved {moved}, order filled {order.filled_qty}")
    notional = order.filled_qty * order.avg_fill_price
    spent = before.cash - after.cash
    allowance = max(FEE_FLOOR, notional * FEE_ALLOWANCE)
    _require(
        notional <= spent <= notional + allowance,
        f"cash moved {spent} for a fill of {notional}: positions, cash and orders "
        "must come from one consistent read",
    )


def check_snapshot_includes_filled_cancelled_and_rejected_orders(
    factory: HarnessFactory,
) -> None:
    harness = factory()
    first, second = harness.symbols
    filled_id, cancelled_id, rejected_id = (_intent_id("terminal", n) for n in (1, 2, 3))
    _submitted(harness, _order(harness, filled_id, first, marketable=True))
    to_cancel = _submitted(harness, _order(harness, cancelled_id, second, marketable=False))
    to_reject = _submitted(harness, _order(harness, rejected_id, second, marketable=False))
    cancel = harness.broker.cancel(str(to_cancel.broker_order_id))
    _require(cancel.status is SubmitStatus.SUBMITTED, f"cancel of an open order failed: {cancel}")
    harness.reject(str(to_reject.broker_order_id))
    snap = _snapshot(harness)
    _require(_one_tagged(snap, filled_id).state is OrderState.FILLED, "filled order missing")
    _require(_one_tagged(snap, cancelled_id).state is OrderState.CANCELLED, "cancelled missing")
    rejected = _one_tagged(snap, rejected_id)
    # A rejection code the adapter has not verified may show as UNKNOWN_UNFILLED: that is
    # the cautious reading (still open), never a guess that it traded.
    _require(
        rejected.state in (OrderState.REJECTED, OrderState.UNKNOWN_UNFILLED),
        f"rejected order reported as {rejected.state}",
    )
    _require(rejected.filled_qty == 0, "a rejected order has no fills")


def check_snapshot_orders_are_scoped_to_the_session(factory: HarnessFactory) -> None:
    harness = factory()
    iid = _intent_id("scope")
    _submitted(harness, _order(harness, iid, harness.symbols[0], marketable=False))
    _require(len(_tagged(_snapshot(harness), iid)) == 1, "today's order missing from today")
    earlier = harness.session - timedelta(days=7)
    old = _snapshot(harness, earlier)
    _require(old.session == earlier, "snapshot.session must be the session asked for")
    _require(not _tagged(old, iid), "an order from another session was reported")


def check_snapshot_reports_open_orders_from_earlier_sessions(factory: HarnessFactory) -> None:
    harness = factory()
    resting, filled = _intent_id("carry", 1), _intent_id("carry", 2)
    _submitted(harness, _order(harness, resting, harness.symbols[0], marketable=False))
    _submitted(harness, _order(harness, filled, harness.symbols[1], marketable=True))
    foreign_id = harness.foreign_order(harness.symbols[1], ORDER_QTY)
    later = harness.session + timedelta(days=1)
    snap = _snapshot(harness, later)
    _require(snap.session == later, "snapshot.session must be the session asked for")
    carried = _tagged(snap, resting)
    _require(
        len(carried) == 1 and carried[0].state in OPEN_STATES,
        "an order still open from an earlier session must be listed in a later snapshot",
    )
    _require(
        [o for o in snap.orders if o.order_id == foreign_id],
        "a foreign order still open from an earlier session must be listed (it kills)",
    )
    _require(not _tagged(snap, filled), "a finished order from an earlier session was listed")


def check_snapshot_reports_foreign_orders(factory: HarnessFactory) -> None:
    harness = factory()
    ours = _intent_id("foreign")
    _submitted(harness, _order(harness, ours, harness.symbols[0], marketable=False))
    foreign_id = harness.foreign_order(harness.symbols[1], ORDER_QTY)
    snap = _snapshot(harness)
    found = [o for o in snap.orders if o.order_id == foreign_id]
    _require(
        len(found) == 1,
        "an order the engine did not place must be reported (reconciliation kills on it)",
    )
    _require(found[0].client_tag != ours, "a foreign order must not carry our intent id")
    _require(len(_tagged(snap, ours)) == 1, "our own order went missing")


def check_place_sends_exactly_one_request(factory: HarnessFactory) -> None:
    harness = factory()
    before = harness.place_requests()
    _submitted(harness, _order(harness, _intent_id("once"), harness.symbols[0], marketable=True))
    _require(harness.place_requests() - before == 1, "place() must send exactly one request")
    _snapshot(harness)
    harness.broker.quotes(harness.symbols)
    _require(harness.place_requests() - before == 1, "reads must never create orders")


def check_unclear_reply_is_uncertain_and_never_retried(factory: HarnessFactory) -> None:
    kinds = tuple(factory().unclear_reply_kinds)
    _require(kinds, "the harness must simulate at least one unclear reply kind")
    for n, kind in enumerate(kinds, start=1):
        harness = factory()
        iid = _intent_id("unclear", n)
        order = _order(harness, iid, harness.symbols[0], marketable=False)
        before = harness.place_requests()
        harness.lose_next_reply(kind, iid)
        try:
            result: SubmitResult | None = harness.broker.place(order)
        except Exception:  # allowed: the engine records any exception as UNCERTAIN
            result = None
        if result is not None:
            _require(
                result.status is SubmitStatus.UNCERTAIN,
                f"{kind}: an unclear reply must be UNCERTAIN, got {result}",
            )
        _require(harness.place_requests() - before == 1, f"{kind}: place() must not retry")
        snap = _snapshot(harness)
        _require(
            len(_tagged(snap, iid)) == 1,
            f"{kind}: the order created before the reply was lost must be visible by its tag",
        )
        _require(harness.place_requests() - before == 1, f"{kind}: something resent the order")


def check_definitive_refusal_is_rejected_with_no_order(factory: HarnessFactory) -> None:
    harness = factory()
    iid = _intent_id("refused")
    order = _order(harness, iid, harness.symbols[0], marketable=True)
    before = harness.place_requests()
    harness.refuse_next(iid)
    result = _place(harness, order)
    _require(result.status is SubmitStatus.REJECTED_BY_BROKER, f"refusal reported as {result}")
    _require(harness.place_requests() - before == 1, "a refused order must not be retried")
    _require(not _tagged(_snapshot(harness), iid), "a refused order must not exist")


def check_unknown_raw_status_is_classified_from_fills(factory: HarnessFactory) -> None:
    harness = factory()
    first, second = harness.symbols
    resting, filled, partial = (_intent_id("unknown", n) for n in (1, 2, 3))
    resting_id = _submitted(harness, _order(harness, resting, first, marketable=False))
    filled_id = _submitted(harness, _order(harness, filled, second, marketable=True))
    partial_id = _submitted(harness, _order(harness, partial, second, marketable=False))
    harness.fill(str(partial_id.broker_order_id), Decimal(2))
    snap = _snapshot(harness)
    _require(_one_tagged(snap, partial).state is OrderState.PARTIAL, "partial fill misreported")
    for placed in (resting_id, filled_id, partial_id):
        harness.set_unknown_status(str(placed.broker_order_id))
    snap = _snapshot(harness)  # must not raise
    expected = {
        resting: OrderState.UNKNOWN_UNFILLED,
        filled: OrderState.FILLED,
        partial: OrderState.PARTIAL,
    }
    for tag, state in expected.items():
        order = _one_tagged(snap, tag)
        _require(
            order.state is state,
            f"unknown status {order.raw_status!r} with {order.filled_qty}/{order.qty} filled "
            f"must be {state}, got {order.state}",
        )


def check_cancel_works_on_an_open_order(factory: HarnessFactory) -> None:
    harness = factory()
    iid = _intent_id("cancel")
    placed = _submitted(harness, _order(harness, iid, harness.symbols[0], marketable=False))
    _require(_one_tagged(_snapshot(harness), iid).state in OPEN_STATES, "order should be open")
    before = harness.cancel_requests()
    result = harness.broker.cancel(str(placed.broker_order_id))
    if not isinstance(result, SubmitResult):
        raise AssertionError(f"cancel returned {type(result).__name__}")
    _require(result.status is SubmitStatus.SUBMITTED, f"cancel of an open order: {result}")
    _require(harness.cancel_requests() - before == 1, "cancel() must send exactly one request")
    order = _one_tagged(_snapshot(harness), iid)
    _require(order.state is OrderState.CANCELLED, f"cancelled order reported as {order.state}")
    _require(order.filled_qty == 0, "a cancelled resting order has no fills")


def check_failed_read_raises_broker_error(factory: HarnessFactory) -> None:
    harness = factory()
    harness.fail_next_read()
    try:
        harness.broker.snapshot(harness.session)
    except BrokerError:
        pass
    else:
        raise AssertionError("a failed read must raise BrokerError, not return a snapshot")
    _snapshot(harness)  # and the adapter recovers on the next read


#: Every check, by name, in a stable order.
BROKER_CHECKS: tuple[tuple[str, Check], ...] = (
    ("account_id_is_stable_and_non_empty", check_account_id_is_stable_and_non_empty),
    (
        "quotes_are_timestamped_and_omit_unknown_symbols",
        check_quotes_are_timestamped_and_omit_unknown_symbols,
    ),
    ("quote_time_is_the_brokers_own", check_quote_time_is_the_brokers_own),
    (
        "place_tags_the_order_and_it_is_visible_by_tag",
        check_place_tags_the_order_and_it_is_visible_by_tag,
    ),
    ("snapshot_is_one_consistent_read", check_snapshot_is_one_consistent_read),
    (
        "snapshot_includes_filled_cancelled_and_rejected_orders",
        check_snapshot_includes_filled_cancelled_and_rejected_orders,
    ),
    ("snapshot_orders_are_scoped_to_the_session", check_snapshot_orders_are_scoped_to_the_session),
    (
        "snapshot_reports_open_orders_from_earlier_sessions",
        check_snapshot_reports_open_orders_from_earlier_sessions,
    ),
    ("snapshot_reports_foreign_orders", check_snapshot_reports_foreign_orders),
    ("place_sends_exactly_one_request", check_place_sends_exactly_one_request),
    (
        "unclear_reply_is_uncertain_and_never_retried",
        check_unclear_reply_is_uncertain_and_never_retried,
    ),
    (
        "definitive_refusal_is_rejected_with_no_order",
        check_definitive_refusal_is_rejected_with_no_order,
    ),
    (
        "unknown_raw_status_is_classified_from_fills",
        check_unknown_raw_status_is_classified_from_fills,
    ),
    ("cancel_works_on_an_open_order", check_cancel_works_on_an_open_order),
    ("failed_read_raises_broker_error", check_failed_read_raises_broker_error),
)


def broker_conformance_tests(
    factory: HarnessFactory, *, only: Iterable[str] | None = None
) -> list[tuple[str, Callable[[], None]]]:
    """``(name, fn)`` pairs, one per check, each bound to ``factory``. ``only`` limits
    the run to the named checks (unknown names raise ``KeyError``)."""

    names = dict(BROKER_CHECKS)
    selected = list(names) if only is None else list(only)
    for name in selected:
        if name not in names:
            raise KeyError(f"no broker conformance check named {name!r}")

    def bind(check: Check) -> Callable[[], None]:
        return lambda: check(factory)

    return [(name, bind(names[name])) for name in selected]


def run_broker_conformance(
    factory: HarnessFactory, *, only: Iterable[str] | None = None
) -> list[str]:
    """Run every check (or ``only`` those named). Returns the names that passed.

    Raises ``AssertionError`` listing every failing check, with its reason, if any fail.
    """

    passed: list[str] = []
    failures: list[str] = []
    for name, run in broker_conformance_tests(factory, only=only):
        try:
            run()
        except AssertionError as exc:
            failures.append(f"{name}: {exc}")
        except Exception as exc:
            detail = traceback.format_exception_only(type(exc), exc)[-1].strip()
            failures.append(f"{name}: raised {detail}")
        else:
            passed.append(name)
    if failures:
        raise AssertionError(
            f"{len(failures)} of {len(failures) + len(passed)} broker conformance checks "
            "failed:\n  " + "\n  ".join(failures)
        )
    return passed


__all__ = [
    "BROKER_CHECKS",
    "ORDER_QTY",
    "BrokerHarness",
    "Check",
    "HarnessFactory",
    "broker_conformance_tests",
    "check_account_id_is_stable_and_non_empty",
    "check_cancel_works_on_an_open_order",
    "check_definitive_refusal_is_rejected_with_no_order",
    "check_failed_read_raises_broker_error",
    "check_place_sends_exactly_one_request",
    "check_place_tags_the_order_and_it_is_visible_by_tag",
    "check_quote_time_is_the_brokers_own",
    "check_quotes_are_timestamped_and_omit_unknown_symbols",
    "check_snapshot_includes_filled_cancelled_and_rejected_orders",
    "check_snapshot_is_one_consistent_read",
    "check_snapshot_orders_are_scoped_to_the_session",
    "check_snapshot_reports_foreign_orders",
    "check_snapshot_reports_open_orders_from_earlier_sessions",
    "check_unclear_reply_is_uncertain_and_never_retried",
    "check_unknown_raw_status_is_classified_from_fills",
    "run_broker_conformance",
]

# Writing a broker adapter

foundry-exec talks to a broker through one small protocol,
`foundry_exec.core.broker.Broker`. Two adapters ship with the package (Alpaca paper over
REST, Moomoo paper over MCP) and the core ships `SimulatedBroker`. This guide explains
the contract, how to prove an adapter meets it with the published conformance suite,
and walks through an outline for an Interactive Brokers adapter, which is **not**
shipped.

Paper trading only. Every adapter in this repository is paper-only by construction,
and a new one should be too: real-money, crypto, options and non-US markets are out of
scope for foundry-exec.

## Why the contract is strict

The engine's safety guarantees are only as good as what the adapter tells it:

| Engine guarantee | What it needs from the adapter |
|---|---|
| Durable claim before any send, at most one send per intent | `place` sends once and never retries, not even on a timeout |
| An unclear outcome is never retried and is found by reconciliation | `place` returns `UNCERTAIN` (or raises) for anything unclear, and the order it may have created is visible in the next snapshot **by its tag** |
| Any reconciliation break suspends; an unclaimed order kills | `snapshot` reports every order of the session (filled, cancelled, rejected, and orders it did not place), plus every older order that is still open, each with the client tag it was placed with |
| Positions and cash reconcile exactly (cent rounding only) | `snapshot` is one consistent read: positions, cash and orders describe the same moment |
| Unknown statuses are never guessed (decision 2026-11-21) | raw statuses go through `classify_status`, so an unknown string is classified from fill quantities only |
| Stale prices are withheld | `quotes` carry the broker's own observation time (never the local clock), and omit what cannot be quoted |

An adapter that "helpfully" retries a timed-out order, drops orders it did not place,
or maps an unfamiliar status to `CANCELLED` silently breaks one of these guarantees.
The conformance suite exists to catch exactly that.

## The contract

```python
class Broker(Protocol):
    account_id: str

    def snapshot(self, session: date) -> BrokerSnapshot: ...
    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]: ...
    def place(self, order: PricedOrder) -> SubmitResult: ...
    def cancel(self, order_id: str) -> SubmitResult: ...
```

**`account_id`**: a stable, non-empty identifier of the one account this adapter
trades. The engine binds its state folder to it and refuses to run against another.

**`snapshot(session)`**: one consistent read of

- `cash`: economic cash as a `Decimal` (what a ledger would project: starting cash,
  minus buys, plus sells, minus fees). If the broker reports something else (Moomoo's
  `balance` withholds short proceeds, for example), convert it.
- `positions`: every position, signed (negative is short), each with the broker's mark
  in `Position.price` (used only to bound short financing).
- `orders`: every order **created on `session`** (US/Eastern calendar day), whatever
  its state and whoever placed it, as `BrokerOrder(order_id, client_tag, symbol, side,
  qty, filled_qty, avg_fill_price, raw_status, state)`. `client_tag` is the tag the
  order was placed with (`""` if none); `state` comes from
  `classify_status(raw_status, qty, filled_qty, YOUR_STATUS_MAP)`. Also include every
  order created **before** `session` that is still open (classified `WORKING`,
  `PARTIAL` or `UNKNOWN_UNFILLED`), whoever placed it: it can still trade, so the
  engine must see it (an unclaimed one kills, a claimed one left open after its
  session suspends). Leave out orders created after `session`. If the broker has an
  open-orders endpoint, read it; if it does not, read a bounded look-back window of
  history and document the window.
- `observed_at`: an aware timestamp from the injected clock.

If the broker needs several requests for this, bracket them: read orders, then cash and
positions, then orders again, and only return when the two order reads agree (both
shipped adapters do this, retrying a few times and then raising `BrokerError`). A fill
that lands between the position read and the cash read otherwise shows up as a break,
which suspends trading.

If a read fails, is truncated (a full page you did not follow), or returns a shape you
have not verified, raise `BrokerError` (or a subclass). Never return a partial snapshot.

**`quotes(symbols)`**: a mapping of symbol to `Quote(symbol, bid, ask, at)` where `at`
is the timezone-aware time **the broker observed** the quote, not the time you asked.
Omit a symbol you cannot quote or whose row is malformed; never substitute a last
price, a cached value or zero. Return nothing for symbols that were not asked for.

**`place(order)`**: send one day limit order for `order.symbol`, `order.side`,
`order.quantity` shares at `order.limit_text`, tagged with `order.intent_id` in the
broker's client order id (or order reference / remark field). Exactly one request, no
retries, ever. Return:

- `SUBMITTED` with the broker order id when the broker acknowledged it;
- `REJECTED_BY_BROKER` only when the broker **definitively refused and no order
  exists** (or you refused it locally before sending anything);
- `UNCERTAIN` for everything else: timeout, connection reset, 5xx, a body you cannot
  parse, a success body without an order id, a reply whose tag is not the one you sent.

Raising is tolerated (the engine records any exception from `place` as `UNCERTAIN`),
but returning `UNCERTAIN` keeps the message in the audit log.

**`cancel(order_id)`**: ask the broker once to cancel one order. Same result rules:
`SUBMITTED` when the broker accepted the request, `REJECTED_BY_BROKER` when it refused
(no such order, already filled), `UNCERTAIN` otherwise. The engine only ever calls it
for orders whose client tag is one of its own claims (`Engine.cancel` checks this and
raises `CancelRefusedError` otherwise), so the adapter does not need its own check.

**Paper only.** Make it impossible to point the adapter at a live account: hard-code
the paper host or port, do not accept a host parameter, refuse credentials or account
ids that look live, and allowlist the exact endpoints or tools you call.

## Running the conformance suite

The suite lives in `foundry_exec.testing.broker_conformance`. You give it a **factory**
returning a fresh `BrokerHarness`: your adapter connected to a backend you can drive
(usually an in-process fake of the broker's API), plus hooks the suite uses to make the
backend do things an adapter cannot do by itself.

```python
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal

from foundry_exec.core.broker import Broker


class MyHarness:
    def __init__(self) -> None:
        self.backend = FakeMyBroker(...)  # your in-memory fake
        self.adapter = MyBrokerAdapter(transport=self.backend, clock=self.backend.clock)

    broker: Broker  # property returning self.adapter
    session: date  # the backend's trading day
    symbols: tuple[str, str] = ("AAA", "BBB")  # two quotable, tradable symbols
    unknown_symbol: str = "ZZZZ"  # well-formed, not quotable
    unclear_reply_kinds: Sequence[str] = ("timeout", "http_500", "garbled")

    def now(self) -> datetime: ...  # backend clock, aware
    def set_price(self, symbol: str, price: Decimal) -> None: ...
    def fill(self, order_id: str, qty: Decimal | None = None) -> None: ...
    def lose_next_reply(self, kind: str, intent_id: str) -> None: ...
    def refuse_next(self, intent_id: str) -> None: ...
    def reject(self, order_id: str) -> None: ...
    def foreign_order(self, symbol: str, qty: int) -> str: ...
    def set_unknown_status(self, order_id: str) -> None: ...
    def fail_next_read(self) -> None: ...
    def age_quote(self, symbol: str, age: timedelta) -> None: ...  # see below
    def place_requests(self) -> int: ...  # create requests that reached the backend
    def cancel_requests(self) -> int: ...
```

`lose_next_reply(kind, ...)` must let the next create request **create the order**
and then replace the reply the adapter sees with `kind` (raise a timeout, answer 500,
answer garbage). That is the dangerous case: the order exists, and the adapter does not
know it. An error reply (a non-zero error code, say) is only a refusal if you know the
broker created no order; any error you cannot be sure about is `UNCERTAIN`.

`age_quote(symbol, age)` makes the backend report that symbol's quote as observed `age`
before its clock, so the suite can check that the adapter passes the broker's own time
through instead of stamping quotes with the local clock.

Then run it once, or as one pytest test per check:

```python
from foundry_exec.testing.broker_conformance import BROKER_CHECKS, run_broker_conformance

run_broker_conformance(MyHarness)  # raises AssertionError listing every failure


@pytest.mark.parametrize(("name", "check"), BROKER_CHECKS, ids=[n for n, _ in BROKER_CHECKS])
def test_my_broker(name, check):
    check(MyHarness)
```

The checks:

| Check | Fails when |
|---|---|
| `account_id_is_stable_and_non_empty` | the id is empty, changes, or differs from `snapshot.account_id` |
| `quotes_are_timestamped_and_omit_unknown_symbols` | a quote is naive or from the future, unusable, not around the set price, or an unquotable symbol is returned |
| `place_tags_the_order_and_it_is_visible_by_tag` | the next snapshot does not show exactly one order with the intent id as its tag and the returned order id |
| `snapshot_is_one_consistent_read` | after a fill, position change, cash change and order fill do not agree |
| `snapshot_includes_filled_cancelled_and_rejected_orders` | a terminal order disappears from the session's orders |
| `snapshot_orders_are_scoped_to_the_session` | an order shows up under another session |
| `snapshot_reports_foreign_orders` | an order the engine did not place is missing |
| `snapshot_reports_open_orders_from_earlier_sessions` | a resting order (ours or foreign) from the day before is missing from the next session's snapshot, or a finished order from that day shows up |
| `quote_time_is_the_brokers_own` | after `age_quote`, the quote's time is not the backend's observation time (within one second) |
| `place_sends_exactly_one_request` | `place` sends more than one create request, or a read creates one |
| `unclear_reply_is_uncertain_and_never_retried` | an unclear reply becomes `SUBMITTED` or `REJECTED_BY_BROKER`, is retried, or the created order is not visible by its tag |
| `definitive_refusal_is_rejected_with_no_order` | a refusal is not `REJECTED_BY_BROKER`, is retried, or leaves an order |
| `unknown_raw_status_is_classified_from_fills` | an unknown status raises, or is classified other than FILLED / PARTIAL / UNKNOWN_UNFILLED by fill quantity |
| `cancel_works_on_an_open_order` | cancel of a resting order is not accepted with one request, or the order is not then `CANCELLED` |
| `failed_read_raises_broker_error` | a failed read returns a snapshot or raises something other than `BrokerError` |

The repository runs the suite against all three shipped brokers in
`tests/conformance/test_broker_conformance.py`; the harnesses in
`tests/conformance/broker_harnesses.py` and the fakes in `tests/fakes/` are worked
examples.

**What passing proves.** Passing against a fake shows the adapter is faithful to the
fake. It does not show the fake is faithful to the broker. Before trusting a new
adapter, record real paper-account replies (account, positions, orders in every state,
a refusal, a cancel) and make the fake reproduce them; then run `foundry-exec check`
and `foundry-exec preflight` against the paper account, and a few sessions with
`run --dry-run`, before letting it send.

## Checklist

1. Fix the paper endpoint (host, port, or tool allowlist) in code. No parameter changes it.
2. Write a `STATUS_MAP` with only the statuses you have verified; let `classify_status`
   handle the rest.
3. Build `snapshot` as a bracketed read; raise `BrokerError` on any doubt.
4. Make `place` and `cancel` single-shot; map only verified refusals to
   `REJECTED_BY_BROKER`.
5. Timestamp quotes with the broker's time; omit, never guess.
6. Write a fake of the broker's API with the harness hooks, and pass the conformance suite.
7. Add tests for anything specific to your broker (pagination, multi-page truncation,
   symbol formats, account checks).
8. Document what has and has not been verified against a real paper account.

## Worked outline: Interactive Brokers (not shipped)

foundry-exec does not ship an Interactive Brokers adapter. This is an outline of how one
would meet the contract, for anyone who wants to write it. It assumes the official
`ibapi` client (or a thin wrapper such as `ib_async`) installed as an optional
dependency outside `foundry_exec.core`, talking to TWS or IB Gateway logged into a
**paper** account.

### Paper only

- Connect only to the paper ports: **7497** (TWS paper) or **4002** (IB Gateway
  paper). Refuse 7496 and 4001 (live) by construction; do not accept an arbitrary port.
- After connecting, read `managedAccounts` and require exactly one account whose id
  starts with `DU` (IBKR paper accounts). Refuse anything else. That id is
  `account_id`.
- Refuse to run if the account holds anything but US stock positions, or reports cash
  in more than one currency: the engine reconciles one USD cash balance.

### Tagging: `orderRef` is the client tag

IBKR's `Order.orderRef` is a free-text reference that is echoed on `openOrder`,
`completedOrder` and executions. Set `order.orderRef = priced.intent_id` and report it
as `BrokerOrder.client_tag`. Keep intent ids short and ASCII (the engine's are) and
check the length IBKR accepts on your API version.

Use `permId` as `BrokerOrder.order_id`, not `orderId`: `orderId` is only unique per
client connection, while `permId` is stable across sessions and reconnects. Note that
`permId` arrives with the first `openOrder` / `orderStatus` callback, not when you call
`placeOrder`.

### `snapshot(session)`

Bracketed, as for the shipped adapters:

1. **Orders, first read.** `reqOpenOrders` (or `reqAllOpenOrders`, to include orders
   placed by other clients and TWS itself: foreign orders must be reported) plus
   `reqCompletedOrders(apiOnly=False)` for the day's filled, cancelled and rejected
   orders. IBKR reports no creation time on an open order. Every open order belongs in
   the snapshot whatever day it was created (the protocol includes older open orders),
   so report them all; use
   `completedTime` for completed orders, and when you cannot place an order in a
   session with certainty, report it (an extra order halts the engine, which is safe;
   a missing one hides a break).
2. **Executions.** `reqExecutions` with an `ExecutionFilter` for the account and the
   session's start time. Sum `shares` per `permId` for `filled_qty` and compute the
   volume-weighted `avg_fill_price`. Prefer these sums over the order's own
   `filled` field when they disagree, and if they disagree persistently, raise
   `BrokerError` rather than pick one.
3. **Cash and positions.** `reqAccountSummary` with `TotalCashValue` (USD) for cash and
   `reqPositions` (wait for `positionEnd`) for signed positions; marks from
   `reqPnLSingle` or `MarketPrice` if you need `Position.price`.
4. **Orders, second read.** Repeat step 1 (and 2). If any order's status or fill
   quantity changed, start again; after a few attempts raise `BrokerError`.

Every request has an "end" callback (`openOrderEnd`, `completedOrdersEnd`,
`execDetailsEnd`, `positionEnd`, `accountSummaryEnd`). Wait for each with a timeout; a
missing end is a failed read (`BrokerError`), never a partial snapshot. Also treat
error callbacks for those request ids, and any disconnect during the read, as failures.

Status map (verify on your API version before relying on it):

| IBKR status | `OrderState` |
|---|---|
| `PendingSubmit`, `PreSubmitted`, `Submitted`, `PendingCancel` | `WORKING` (or `PARTIAL` by fills, via `classify_status`) |
| `Filled` | `FILLED` (re-classified from fills if quantities disagree) |
| `Cancelled`, `ApiCancelled` | `CANCELLED` |
| `Inactive` and anything else | leave out of the map: classified from fills, so nothing filled is `UNKNOWN_UNFILLED` (still open, blocks new orders) |

`Inactive` is the classic trap: it can mean rejected, held for a missing permission, or
outside trading hours. Guessing `REJECTED` would let the engine send again while the
order might still be live.

### `quotes(symbols)`

`reqMktData` snapshots (or streaming with `reqMarketDataType(1)` for live data, `3` for
delayed) for each `Stock(symbol, "SMART", "USD")`. Use the tick's own timestamp
(`tickByTick` or the `lastTimestamp`/`RT_VOLUME` time) for `Quote.at`; if the API gives
you no observation time for bid/ask, take the time the tick arrived and keep
`max_quote_age` short. Omit symbols with missing, zero or negative bid/ask, a
`-1` sentinel, or a contract-resolution error.

### `place(order)`

1. Build `Order(action="BUY"/"SELL", orderType="LMT", totalQuantity=qty,
   lmtPrice=limit, tif="DAY", orderRef=intent_id, outsideRth=False)` with
   `account=account_id`. No algos, no `transmit=False` parents, no OCA groups.
2. Call `placeOrder(next_order_id, contract, order)` **once**.
3. Wait (bounded, e.g. 10 seconds) for the first `openOrder` or `orderStatus` callback
   for that `orderId`:
   - received with a `permId`: `SUBMITTED` with `permId` as the broker order id;
   - an `error` callback for that `orderId` with a code you have verified as a
     definitive rejection (for example 201, "Order rejected", with no `openOrder` ever
     seen): `REJECTED_BY_BROKER`;
   - **anything else is `UNCERTAIN`**: the wait timed out, the connection dropped, an
     error code you have not verified (including warnings such as 399 that do not
     cancel the order), or a `permId` you cannot match.
4. Never call `placeOrder` again for the same intent, and never reuse `orderId` to
   "modify" it: `placeOrder` with an existing `orderId` is a modification, which the
   engine does not do.

Reconciliation finds an `UNCERTAIN` order through `reqAllOpenOrders` /
`reqCompletedOrders` by its `orderRef`. If it never appears, the engine suspends after
the claim grace period (10 minutes).

### `cancel(order_id)`

Map the `permId` back to the `orderId` of the connection that placed it (only that
client can cancel by `orderId`; with a master client id you may cancel others), call
`cancelOrder(orderId)` once, and wait for `orderStatus` `Cancelled`/`PendingCancel`
(`SUBMITTED`) or error 10147/161 style replies (order not found / not cancelable:
`REJECTED_BY_BROKER`). Timeout or disconnect: `UNCERTAIN`.

### Testing it

Write a fake `EClient`/`EWrapper` pair that replays recorded callback sequences
(including the out-of-order ones IBKR produces: `orderStatus` before `openOrder`,
duplicate `orderStatus`, executions arriving after `Filled`) and implements the harness
hooks: `lose_next_reply` drops all callbacks for the next order after creating it,
`refuse_next` answers with error 201 and no `openOrder`, `foreign_order` adds an order
with another client id and empty `orderRef`, `set_unknown_status` reports `Inactive` or
an invented status. Pass the conformance suite against that fake, then verify the
recorded shapes against a real paper account before trading with it.

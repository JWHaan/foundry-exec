"""Moomoo **paper** trading over MCP, behind the generic ``Broker`` interface.

Stdlib only (Python 3.11+). Bring your own MCP client: the adapter takes any callable
``call_tool(name, arguments) -> Mapping`` that returns the tool's decoded JSON result.
``MoomooPaperAdapter`` is the strict tool wrapper; ``MoomooPaperBroker`` implements
``foundry_exec.core.broker.Broker`` on top of it::

    broker = MoomooPaperBroker.from_call_tool(call_tool, acc_id="your-paper-account-id")

Verified only against fakes in this package's tests, never against the live server.

Which tools it may call, the part that matters most:

* Only the names in ``READ_TOOLS`` and ``WRITE_TOOLS``. Every call goes through one
  choke point that checks the name against those allowlists first.
* The only write tools are the paper ones, ``sim_trade_input_order`` and
  ``sim_trade_cancel_order``. Real-money (``trading_*``), crypto (``crypto_*``) and
  order-modification tools are refused by name, whatever the MCP server would allow,
  and the allowlists themselves are checked at import time.

US paper market only: ``market`` is pinned to ``US_MARKET`` (100); any other value is
refused, and every symbol is sent as ``US.<ticker>``.

Retry policy:

* **Reads are retried** (``read_attempts`` times, exponential backoff) when the transport
  raises ``TransientError``. A read changes nothing, so repeating it is safe. Any other
  exception from the transport, and a ``TransientError`` once retries run out, is raised
  as ``AdapterError`` (a ``BrokerError``).
* **Writes are never retried.** ``sim_trade_input_order`` and ``sim_trade_cancel_order``
  run exactly once. A timeout or garbled reply returns ``UNCERTAIN``: the order may exist
  at the broker, and only a reconciliation read can tell. Re-sending could place it twice.
* **A non-zero ``ret_code`` on a write is UNCERTAIN** unless its ``ret_msg`` is a known
  refusal (``REFUSAL_MESSAGES``, for example ``backend business error``, which Foundry
  observed live on 2026-11-24 for shorts refused before any order existed). Moomoo
  answers ``ret_code -1`` for every error, gateway timeouts included, and with those the
  order may exist. A message that also mentions a timeout, network or gateway problem
  is UNCERTAIN whatever else it says. UNCERTAIN holds back new orders until
  reconciliation decides; REJECTED_BY_BROKER would not.

Orders: ``snapshot(session)`` lists the session's orders plus any order created in the
``OPEN_ORDER_LOOKBACK_DAYS`` days before it that is still open (Moomoo has no
"all open orders" read the adapter may call). An unclaimed order that has rested for
longer than that is not seen as an order; if it fills, positions and cash break.

Order-history paging fails closed: a ``pagination`` block that is not an object with a
boolean ``has_more``, a full page without one, or pages that repeat an order raise
``BrokerProtocolError`` rather than return a partial list.

Every response is parsed against the shapes observed on the live Moomoo MCP server
(2026-11-19): ``{"ret_code": 0, "ret_msg": ..., "data": {...}}`` with numbers as decimal
strings. Anything unexpected raises ``BrokerProtocolError`` (a ``BrokerError``) instead
of being guessed.

Not verified against the live server: the success shapes of ``sim_trade_input_order``
and ``sim_trade_cancel_order`` (assumed ``data.order_id``), the numeric codes for
partial, rejected and expired orders, and the ``quote_market_snapshot`` row shape
(``code``, ``bid_price``, ``ask_price``, ``update_time`` in epoch milliseconds, as
Foundry's runtime read it). An unrecognised write reply is ``UNCERTAIN``; an
unrecognised status code is classified from the fill quantities; a malformed quote row
is omitted.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from foundry_exec.core.broker import BrokerError
from foundry_exec.core.calendar import ET
from foundry_exec.core.status import classify_status, is_open
from foundry_exec.core.types import (
    BrokerOrder,
    BrokerSnapshot,
    OrderState,
    Position,
    PricedOrder,
    Quote,
    Side,
    SubmitResult,
    SubmitStatus,
    system_clock,
)

READ_TOOLS = frozenset(
    {
        "sim_trade_account_list",
        "sim_trade_position_list",
        "sim_trade_cash_info",
        "sim_trade_history_order_list",
        "sim_trade_max_buy_sell",
        "quote_stock_quote",
        "quote_order_book",
        "quote_market_snapshot",
    }
)
#: The only tools that change anything: paper order placement and cancellation.
WRITE_TOOLS = frozenset({"sim_trade_input_order", "sim_trade_cancel_order"})
_FORBIDDEN = re.compile(r"^(trading_|crypto_)|modify|replace|transfer|withdraw|deposit")
QUOTE_TOOL = "quote_market_snapshot"
QUOTE_BATCH = 400
#: The US market id. The only market this adapter trades.
US_MARKET = 100
#: How far back ``snapshot`` looks for orders from earlier days that are still open.
OPEN_ORDER_LOOKBACK_DAYS = 7
#: ``ret_msg`` fragments (lower case) that mean the broker refused before creating any
#: order. Everything else with a non-zero ``ret_code`` is UNCERTAIN. Unverified against
#: the live server except ``backend business error`` (observed 2026-11-24).
REFUSAL_MESSAGES = (
    "backend business error",
    "insufficient",
    "not enough buying power",
    "market is closed",
    "market closed",
    "invalid symbol",
    "stock not found",
    "short selling is not allowed",
)
#: ``ret_msg`` fragments that mean a cancel request was refused (nothing changed).
CANCEL_REFUSAL_MESSAGES = (
    *REFUSAL_MESSAGES,
    "cannot be cancelled",
    "order not found",
)
#: Fragments that make any reply UNCERTAIN, even one that also matches a refusal.
UNCLEAR_MESSAGES = (
    "timeout",
    "timed out",
    "time out",
    "network",
    "gateway",
    "disconnect",
    "busy",
    "unavailable",
    "try again",
    "retry",
    "unknown",
    "internal",
)


def _check_allowlists() -> None:
    """Fail at import if anyone widens the allowlists past paper and quote tools."""

    for tool in READ_TOOLS | WRITE_TOOLS:
        if _FORBIDDEN.search(tool) or not tool.startswith(("sim_trade_", "quote_")):
            raise RuntimeError(f"{tool} must never be on the Moomoo adapter allowlist")
    if not all(tool.startswith("sim_trade_") for tool in WRITE_TOOLS):
        raise RuntimeError("write tools must be paper (sim_trade_*) tools")
    if READ_TOOLS & WRITE_TOOLS:
        raise RuntimeError("a tool cannot be both a read and a write tool")


_check_allowlists()
_DECIMAL = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
_TICKER = re.compile(r"(US\.)?([A-Z][A-Z0-9]{0,5}(\.[A-Z])?)")
#: Order status codes observed live: 2 working, 4 filled, 5 cancelled. Anything else is
#: classified from the fill quantities (decision 2026-11-21).
STATUS_CODES = {"2": OrderState.WORKING, "4": OrderState.FILLED, "5": OrderState.CANCELLED}
_LONG, _SHORT = 0, 1
#: Rows per order-history page, and the most pages one read may take (the read covers
#: the session plus ``OPEN_ORDER_LOOKBACK_DAYS``).
PAGE_SIZE, MAX_PAGES = 50, 60
#: How many times ``snapshot`` re-reads when orders change during the read.
SNAPSHOT_ATTEMPTS = 3
PLACE_KEYS = frozenset(
    {
        "acc_id",
        "market",
        "symbol",
        "order_side",
        "order_type",
        "qty",
        "price",
        "order_trade_time_type",
        "text",
    }
)


class AdapterError(BrokerError):
    """Base class. A ``BrokerError``, so a failed read is a failed broker read."""


class TransientError(AdapterError):
    """Raise from your transport for retryable failures (timeout, reset, HTTP 5xx)."""


class BrokerProtocolError(AdapterError):
    """The broker replied with something this adapter has not verified."""


class ToolRefusedError(AdapterError):
    """The tool is forbidden, or the arguments are not an exact paper order."""


@dataclass(frozen=True, slots=True)
class WriteResult:
    status: str  # "submitted" | "rejected_by_broker" | "uncertain"
    order_id: str | None = None
    message: str = ""


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BrokerProtocolError(f"{name} must be an object")
    return value


def _data(payload: object, name: str) -> dict[str, Any]:
    body = _object(payload, name)
    code = body.get("ret_code")
    if type(code) is not int:
        raise BrokerProtocolError(f"{name}: missing integer ret_code")
    if code != 0:
        raise BrokerProtocolError(f"{name}: ret_code {code}: {body.get('ret_msg')!r}")
    return _object(body.get("data"), f"{name} data")


def _number(value: object, name: str) -> Decimal:
    if type(value) is str:
        if not _DECIMAL.fullmatch(value):
            raise BrokerProtocolError(f"{name} must be a plain decimal string")
        return Decimal(value)
    if type(value) is int:
        return Decimal(value)
    if type(value) is float:
        return Decimal(repr(value))
    raise BrokerProtocolError(f"{name} must be a number")


def _int(value: object, name: str) -> int:
    if type(value) is not int:
        raise BrokerProtocolError(f"{name} must be an integer")
    return value


def _symbol(value: object) -> str:
    if type(value) is not str or not (match := _TICKER.fullmatch(value)):
        raise BrokerProtocolError(f"symbol {value!r} is not an uppercase US ticker")
    return match.group(2)


def _quote(row: object) -> Quote | None:
    """One ``snapshot_list`` row, or None when it cannot be trusted as a quote."""

    if not isinstance(row, dict) or row.get("suspension"):
        return None
    try:
        symbol = _symbol(row.get("code"))
        bid = _number(row.get("bid_price"), "bid_price")
        ask = _number(row.get("ask_price"), "ask_price")
        stamp = _int(row.get("update_time"), "update_time")
        at = datetime.fromtimestamp(stamp / 1000, UTC)
    except (BrokerProtocolError, OverflowError, OSError, ValueError):
        return None
    if bid <= 0 or ask <= 0:
        return None
    return Quote(symbol, bid, ask, at)


def _fingerprint(orders: tuple[BrokerOrder, ...]) -> tuple[tuple[str, str, Decimal], ...]:
    return tuple(sorted((o.order_id, o.raw_status, o.filled_qty) for o in orders))


def is_refusal(message: object, known: Sequence[str] = REFUSAL_MESSAGES) -> bool:
    """True only for a ``ret_msg`` known to mean "refused, nothing was created"."""

    text = str(message or "").strip().lower()
    if not text or any(word in text for word in UNCLEAR_MESSAGES):
        return False
    return any(word in text for word in known)


def _next_key(payload: object, rows: list[Any]) -> str | None:
    """The next page's key, or None on the last page. Fails closed on anything odd."""

    body = _object(payload, "order history")
    if "pagination" not in body or body["pagination"] is None:
        if len(rows) >= PAGE_SIZE:
            raise BrokerProtocolError("a full order-history page without pagination")
        return None
    page = body["pagination"]
    if not isinstance(page, dict):
        raise BrokerProtocolError("order history: pagination must be an object")
    more = page.get("has_more")
    if type(more) is not bool:
        raise BrokerProtocolError("order history: has_more must be true or false")
    if not more:
        return None
    key = page.get("next_key")
    if not isinstance(key, str) or not key:
        raise BrokerProtocolError("has_more without a next_key")
    return key


class MoomooPaperAdapter:
    def __init__(
        self,
        call_tool: Callable[[str, dict[str, Any]], Mapping[str, Any]],
        *,
        acc_id: str,
        market: int = US_MARKET,
        read_attempts: int = 3,
        backoff_s: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = system_clock,
    ) -> None:
        if not acc_id or read_attempts < 1:
            raise ValueError("acc_id is required and read_attempts must be at least 1")
        if type(market) is not int or market != US_MARKET:
            raise ValueError(f"market must be {US_MARKET} (US): this adapter is US paper only")
        self._call = call_tool
        self.acc_id = str(acc_id)
        self.market = market
        self._attempts = read_attempts
        self._backoff = backoff_s
        self._sleep = sleep
        self._clock = clock

    # -- transport ---------------------------------------------------------------

    def _call_checked(self, tool: str, arguments: dict[str, Any]) -> Mapping[str, Any]:
        """The only place ``call_tool`` is invoked. Refuses anything off the allowlists."""

        if _FORBIDDEN.search(tool) or tool not in READ_TOOLS | WRITE_TOOLS:
            raise ToolRefusedError(f"{tool} is not an allowed Moomoo paper tool")
        return self._call(tool, arguments)

    def _read(self, tool: str, arguments: dict[str, Any]) -> Mapping[str, Any]:
        """One read, retried on ``TransientError``. Every failure is an ``AdapterError``."""

        if tool not in READ_TOOLS:
            raise ToolRefusedError(f"{tool} is not an allowed read tool")
        for attempt in range(1, self._attempts + 1):
            try:
                return self._call_checked(tool, arguments)
            except TransientError:
                if attempt == self._attempts:
                    raise
                self._sleep(self._backoff * 2 ** (attempt - 1))
            except AdapterError:
                raise
            except Exception as exc:  # the transport's own errors: a failed read
                raise AdapterError(f"{tool} failed: {type(exc).__name__}: {exc}"[:300]) from exc
        raise AssertionError("unreachable")

    def _write_once(
        self, tool: str, arguments: dict[str, Any], refusals: Sequence[str] = REFUSAL_MESSAGES
    ) -> WriteResult:
        if _FORBIDDEN.search(tool) or tool not in WRITE_TOOLS:
            raise ToolRefusedError(f"{tool} is not an allowed paper write tool")
        try:
            reply = self._call_checked(tool, arguments)
        except Exception as exc:  # any failure after sending is an unknown outcome
            return WriteResult("uncertain", None, f"{type(exc).__name__}: {exc}"[:200])
        if not isinstance(reply, dict) or type(reply.get("ret_code")) is not int:
            return WriteResult("uncertain", None, "unrecognised reply")
        if reply["ret_code"] != 0:
            message = f"ret_code {reply['ret_code']}: {reply.get('ret_msg', '')}"[:200]
            if is_refusal(reply.get("ret_msg"), refusals):
                return WriteResult("rejected_by_broker", None, message)
            # Not a known refusal: the order may exist. Reconciliation decides.
            return WriteResult("uncertain", None, message)
        data = reply.get("data")
        order_id = data.get("order_id") if isinstance(data, dict) else None
        if order_id is None or not str(order_id).strip():
            return WriteResult("uncertain", None, "success reply without an order id")
        return WriteResult("submitted", str(order_id), str(reply.get("ret_msg", ""))[:200])

    # -- reads -------------------------------------------------------------------

    def verify_account(self) -> None:
        """The configured paper account must be listed exactly once, under ``market``."""

        data = _data(self._read("sim_trade_account_list", {}), "account list")
        rows = data.get("accounts")
        if not isinstance(rows, list):
            raise BrokerProtocolError("account list: accounts must be a list")
        hits = [r for r in rows if isinstance(r, dict) and str(r.get("account_id")) == self.acc_id]
        if len(hits) != 1 or hits[0].get("market_id") != self.market:
            raise BrokerProtocolError("paper account is not listed exactly once for this market")

    def positions(self) -> tuple[Position, ...]:
        args = {"acc_id": self.acc_id, "market": self.market}
        data = _data(self._read("sim_trade_position_list", args), "position list")
        rows = data.get("positions")
        if not isinstance(rows, list):
            raise BrokerProtocolError("position list: positions must be a list")
        result: list[Position] = []
        seen: set[str] = set()
        for row in rows:
            row = _object(row, "position row")
            symbol = _symbol(row.get("symbol"))
            quantity = _number(row.get("qty"), "qty")
            if quantity == 0:
                continue  # closed today, still listed
            kind = _int(row.get("pstn_type"), "pstn_type")
            if kind not in (_LONG, _SHORT) or (kind == _SHORT) != (quantity < 0):
                raise BrokerProtocolError(f"{symbol}: pstn_type {kind} disagrees with qty")
            price = _number(row.get("cur_price"), "cur_price")
            value = _number(row.get("mv"), "mv")
            if abs(quantity * price - value) > max(
                Decimal("0.01"), abs(quantity) * Decimal("0.01")
            ):
                raise BrokerProtocolError(f"{symbol}: mv disagrees with qty x cur_price")
            if symbol in seen:
                raise BrokerProtocolError(f"{symbol} listed twice")
            seen.add(symbol)
            result.append(Position(symbol, quantity, price))
        return tuple(result)

    def cash(self) -> Decimal:
        """Economic cash, ``total_asset - long_mv - short_mv`` (``short_mv`` is negative).

        Moomoo's ``balance`` withholds part of short proceeds as margin, so it is not the
        cash a ledger projects once a short is open.
        """

        args = {"acc_id": self.acc_id}
        data = _data(self._read("sim_trade_cash_info", args), "cash info")
        long_mv = _number(data.get("long_mv"), "long_mv")
        short_mv = _number(data.get("short_mv"), "short_mv")
        if long_mv < 0 or short_mv > 0:
            raise BrokerProtocolError("long_mv must be >= 0 and short_mv <= 0")
        return _number(data.get("total_asset"), "total_asset") - long_mv - short_mv

    def orders(self, session: date) -> tuple[BrokerOrder, ...]:
        """This account's orders created on ``session`` (ET), plus still-open orders
        created in the ``OPEN_ORDER_LOOKBACK_DAYS`` before it. Every page."""

        start = datetime(session.year, session.month, session.day, tzinfo=ET)
        begin = start - timedelta(days=OPEN_ORDER_LOOKBACK_DAYS)
        bounds = (int(begin.timestamp() * 1e6), int((start + timedelta(days=1)).timestamp() * 1e6))
        result: list[BrokerOrder] = []
        seen: set[str] = set()
        next_key: str | None = None
        for _ in range(MAX_PAGES):
            args: dict[str, Any] = {
                "acc_id": self.acc_id,
                "market": self.market,
                "time_begin": bounds[0],
                "time_end": bounds[1],
                "page_size": PAGE_SIZE,
            }
            if next_key is not None:
                args["next_key"] = next_key
            payload = self._read("sim_trade_history_order_list", args)
            data = _data(payload, "order history")
            rows = data.get("orders")
            if not isinstance(rows, list):
                raise BrokerProtocolError("order history: orders must be a list")
            for row in rows:
                try:
                    created, order = self._order(_object(row, "order row"))
                except (OverflowError, OSError, ValueError) as exc:  # out-of-range values
                    raise BrokerProtocolError(f"order row: {exc}") from exc
                if order.order_id in seen:
                    raise BrokerProtocolError("order history pages repeat an order")
                seen.add(order.order_id)
                if created == session or (created < session and is_open(order.state)):
                    result.append(order)
            next_key = _next_key(payload, rows)
            if next_key is None:
                return tuple(result)
        raise BrokerProtocolError(f"order history exceeds {MAX_PAGES} pages")

    @staticmethod
    def _order(row: dict[str, Any]) -> tuple[date, BrokerOrder]:
        """One order row, with the ET date it was created."""

        created = datetime.fromtimestamp(_int(row.get("create_time"), "create_time") / 1e6, UTC)
        side = {1: Side.BUY, 2: Side.SELL}.get(_int(row.get("side"), "side"))
        if side is None:
            raise BrokerProtocolError("side must be 1 or 2")
        quantity = _number(row.get("qty"), "qty")
        filled = _number(row.get("cum_qty"), "cum_qty")
        if quantity <= 0 or not 0 <= filled <= quantity:
            raise BrokerProtocolError("need 0 <= cum_qty <= qty and qty > 0")
        average = None
        if filled > 0:
            average = _number(row.get("avg_fill_price"), "avg_fill_price")
            if average <= 0:
                raise BrokerProtocolError("a fill needs a positive avg_fill_price")
        code = str(_int(row.get("status"), "status"))
        if STATUS_CODES.get(code) is OrderState.FILLED and filled != quantity:
            raise BrokerProtocolError("filled status with a partial cumulative fill")
        # An unverified code is classified from the fill quantities, never guessed.
        state = classify_status(code, quantity, filled, STATUS_CODES)
        text = row.get("text") or ""
        if not isinstance(text, str) or not text.isprintable():
            raise BrokerProtocolError("order text must be printable")
        order_id = row.get("order_id")
        if order_id is None or not str(order_id).strip():
            raise BrokerProtocolError("order row without an order_id")
        return created.astimezone(ET).date(), BrokerOrder(
            order_id=str(order_id),
            client_tag=text,
            symbol=_symbol(row.get("symbol")),
            side=side,
            qty=quantity,
            filled_qty=filled,
            avg_fill_price=average,
            raw_status=code,
            state=state,
        )

    def snapshot(self, session: date) -> BrokerSnapshot:
        """Orders, then cash and positions, then orders again. Returned only when both
        order reads agree, so a fill landing mid-read cannot split the picture."""

        for _ in range(SNAPSHOT_ATTEMPTS):
            before = self.orders(session)
            cash = self.cash()
            positions = self.positions()
            after = self.orders(session)
            if _fingerprint(before) == _fingerprint(after):
                return BrokerSnapshot(
                    account_id=self.acc_id,
                    session=session,
                    observed_at=self._clock(),
                    cash=cash,
                    positions=positions,
                    orders=after,
                )
        raise BrokerProtocolError("orders kept changing while reading the account")

    def quotes(self, symbols: Iterable[str]) -> dict[str, Quote]:
        """Bid/ask with the broker's update time, via ``quote_market_snapshot``.

        A symbol that is not a plain US ticker is never sent; a row that is malformed,
        suspended or without a two-sided quote is omitted, never guessed.
        """

        wanted: list[str] = []
        for symbol in sorted(set(symbols)):
            if _TICKER.fullmatch(symbol) and not symbol.startswith("US."):
                wanted.append(symbol)
        out: dict[str, Quote] = {}
        for start in range(0, len(wanted), QUOTE_BATCH):
            codes = [f"US.{s}" for s in wanted[start : start + QUOTE_BATCH]]
            data = _data(self._read(QUOTE_TOOL, {"code_list": codes}), "quote snapshot")
            rows = data.get("snapshot_list")
            if not isinstance(rows, list):
                raise BrokerProtocolError("quote snapshot: snapshot_list must be a list")
            for row in rows:
                quote = _quote(row)
                if quote is not None and quote.symbol in wanted:
                    out[quote.symbol] = quote
        return out

    # -- writes (single attempt) ------------------------------------------------

    def place_limit_order(self, arguments: Mapping[str, Any]) -> WriteResult:
        """Send one paper limit order exactly as approved. Never retried."""

        args = dict(arguments)
        if set(args) != PLACE_KEYS:
            raise ToolRefusedError(
                "order arguments must be exactly " + ", ".join(sorted(PLACE_KEYS))
            )

        def exact_int(key: str, allowed: tuple[int, ...]) -> bool:
            # type() and not isinstance(): True == 1 in Python, and a bool is never an enum.
            return type(args[key]) is int and args[key] in allowed

        checks = (
            (args["acc_id"] == self.acc_id, "acc_id is not this paper account"),
            (exact_int("market", (self.market,)), "market mismatch"),
            (exact_int("order_side", (1, 2)), "order_side must be 1 (buy) or 2 (sell)"),
            (exact_int("order_type", (1,)), "limit orders only"),
            (exact_int("order_trade_time_type", (1,)), "intraday orders only"),
            (isinstance(args["text"], str) and bool(_TEXT.fullmatch(args["text"])), "text"),
        )
        for ok, why in checks:
            if not ok:
                raise ToolRefusedError(why)
        _symbol(args["symbol"])
        for key in ("qty", "price"):
            value = args[key]
            if type(value) is not str or not _DECIMAL.fullmatch(value) or Decimal(value) <= 0:
                raise ToolRefusedError(f"{key} must be a positive decimal string")
        return self._write_once("sim_trade_input_order", args)

    def cancel_order(self, order_id: str) -> WriteResult:
        """Cancel one order on this paper account. Never retried."""

        if not str(order_id).strip():
            raise ToolRefusedError("order_id is required")
        args = {"acc_id": self.acc_id, "market": self.market, "order_id": str(order_id)}
        return self._write_once("sim_trade_cancel_order", args, CANCEL_REFUSAL_MESSAGES)


def order_arguments(order: PricedOrder, acc_id: str, market: int = US_MARKET) -> dict[str, object]:
    """The exact ``sim_trade_input_order`` arguments for ``order``."""

    return {
        "acc_id": acc_id,
        "market": market,
        "symbol": f"US.{order.symbol}",
        "order_side": 1 if order.side is Side.BUY else 2,
        "order_type": 1,  # limit
        "qty": str(order.quantity),
        "price": order.limit_text,
        "order_trade_time_type": 1,  # intraday: expires at the close
        "text": order.intent_id,
    }


QuoteSource = Callable[[Iterable[str]], Mapping[str, Quote]]


class MoomooPaperBroker:
    """``Broker`` over the Moomoo MCP paper tools.

    Quotes come from the MCP ``quote_market_snapshot`` tool unless you pass
    ``quote_source``: any callable returning ``{symbol: Quote}`` with the broker's
    observation timestamps (useful when you already have a market data feed).
    """

    def __init__(
        self,
        adapter: MoomooPaperAdapter,
        quote_source: QuoteSource | None = None,
        *,
        market: int | None = None,
    ) -> None:
        if market is not None and market != adapter.market:
            raise ValueError(f"market {market} differs from the adapter's {adapter.market}")
        self.adapter = adapter
        self.quote_source = quote_source
        self.market = adapter.market
        self.adapter.verify_account()
        self.account_id = self.adapter.acc_id

    @classmethod
    def from_call_tool(
        cls,
        call_tool: Callable[[str, dict[str, Any]], Mapping[str, Any]],
        *,
        acc_id: str,
        market: int = US_MARKET,
        quote_source: QuoteSource | None = None,
        **adapter_options: Any,
    ) -> MoomooPaperBroker:
        """Wrap an MCP ``call_tool`` callable for paper account ``acc_id``.
        ``adapter_options`` go to ``MoomooPaperAdapter`` (``read_attempts``, ``clock``...)."""

        adapter = MoomooPaperAdapter(call_tool, acc_id=acc_id, market=market, **adapter_options)
        return cls(adapter, quote_source)

    def snapshot(self, session: date) -> BrokerSnapshot:
        return self.adapter.snapshot(session)

    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]:
        if self.quote_source is not None:
            return self.quote_source(symbols)
        return self.adapter.quotes(symbols)

    def place(self, order: PricedOrder) -> SubmitResult:
        try:
            result = self.adapter.place_limit_order(
                order_arguments(order, self.account_id, self.market)
            )
        except ToolRefusedError as exc:  # refused here, before anything was sent
            return SubmitResult(
                SubmitStatus.REJECTED_BY_BROKER, None, f"refused before sending: {exc}"
            )
        return SubmitResult(SubmitStatus(result.status), result.order_id, result.message)

    def cancel(self, order_id: str) -> SubmitResult:
        try:
            result = self.adapter.cancel_order(order_id)
        except ToolRefusedError as exc:
            return SubmitResult(
                SubmitStatus.REJECTED_BY_BROKER, None, f"refused before sending: {exc}"
            )
        return SubmitResult(
            SubmitStatus(result.status), result.order_id or order_id, result.message
        )


#: Earlier name, kept for compatibility.
MoomooBroker = MoomooPaperBroker


__all__: Sequence[str] = [
    "CANCEL_REFUSAL_MESSAGES",
    "OPEN_ORDER_LOOKBACK_DAYS",
    "QUOTE_TOOL",
    "READ_TOOLS",
    "REFUSAL_MESSAGES",
    "STATUS_CODES",
    "UNCLEAR_MESSAGES",
    "US_MARKET",
    "WRITE_TOOLS",
    "AdapterError",
    "BrokerProtocolError",
    "MoomooBroker",
    "MoomooPaperAdapter",
    "MoomooPaperBroker",
    "QuoteSource",
    "ToolRefusedError",
    "TransientError",
    "WriteResult",
    "is_refusal",
    "order_arguments",
]

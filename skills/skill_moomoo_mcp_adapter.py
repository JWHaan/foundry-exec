"""A strict wrapper around the Moomoo MCP paper-trading tools.

Stdlib only (Python 3.11+). Bring your own MCP client: the adapter takes any callable
``call_tool(name, arguments) -> dict`` that returns the tool's decoded JSON result.

Retry policy, the part that matters:

* **Reads are retried** (``read_attempts`` times, exponential backoff) when the transport
  raises ``TransientError``. A read changes nothing, so repeating it is safe.
* **Writes are never retried.** ``sim_trade_input_order`` and ``sim_trade_cancel_order``
  run exactly once. A timeout or garbled reply returns ``UNCERTAIN``: the order may exist
  at the broker, and only a reconciliation read can tell. Re-sending could place it twice.

Every response is parsed against the shapes observed on the live Moomoo MCP server
(2026-11-19): ``{"ret_code": 0, "ret_msg": ..., "data": {...}}`` with numbers as decimal
strings. Anything unexpected raises ``BrokerProtocolError`` instead of being guessed.

Real-money (``trading_*``), crypto and order-modification tools are refused by name,
whatever the transport would allow.

Not verified by this package against the live server: the success shape of
``sim_trade_input_order`` (assumed ``data.order_id``) and the numeric codes for partial,
rejected and expired orders. An unrecognised placement reply is reported as
``UNCERTAIN``; an unrecognised status code is classified from the fill quantities.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from .skill_recon_guard import ET, BrokerOrder, BrokerState, OrderState, Position, Side

READ_TOOLS = frozenset(
    {
        "sim_trade_account_list",
        "sim_trade_position_list",
        "sim_trade_cash_info",
        "sim_trade_history_order_list",
        "sim_trade_max_buy_sell",
        "quote_stock_quote",
        "quote_order_book",
    }
)
WRITE_TOOLS = frozenset({"sim_trade_input_order", "sim_trade_cancel_order"})
_FORBIDDEN = re.compile(r"^(trading_|crypto_)|^sim_trade_modify_order$")
_DECIMAL = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
_TICKER = re.compile(r"(US\.)?([A-Z][A-Z0-9]{0,5}(\.[A-Z])?)")
#: Order status codes observed live: 2 working, 4 filled, 5 cancelled.
STATUS_CODES = {2: OrderState.WORKING, 4: OrderState.FILLED, 5: OrderState.CANCELLED}
_LONG, _SHORT = 0, 1
PAGE_SIZE, MAX_PAGES = 50, 20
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


class AdapterError(Exception):
    """Base class."""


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


def _number(value: object, name: str) -> float:
    if type(value) is str:
        if not _DECIMAL.fullmatch(value):
            raise BrokerProtocolError(f"{name} must be a plain decimal string")
        return float(value)
    if type(value) in (int, float):
        return float(value)  # type: ignore[arg-type]
    raise BrokerProtocolError(f"{name} must be a number")


def _int(value: object, name: str) -> int:
    if type(value) is not int:
        raise BrokerProtocolError(f"{name} must be an integer")
    return value


def _symbol(value: object) -> str:
    if type(value) is not str or not (match := _TICKER.fullmatch(value)):
        raise BrokerProtocolError(f"symbol {value!r} is not an uppercase US ticker")
    return match.group(2)


class MoomooPaperAdapter:
    def __init__(
        self,
        call_tool: Callable[[str, dict[str, Any]], Mapping[str, Any]],
        *,
        acc_id: str,
        market: int = 100,
        read_attempts: int = 3,
        backoff_s: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not acc_id or read_attempts < 1:
            raise ValueError("acc_id is required and read_attempts must be at least 1")
        self._call = call_tool
        self.acc_id = str(acc_id)
        self.market = market
        self._attempts = read_attempts
        self._backoff = backoff_s
        self._sleep = sleep
        self._clock = clock

    # -- transport ---------------------------------------------------------------

    def _read(self, tool: str, arguments: dict[str, Any]) -> Mapping[str, Any]:
        if tool not in READ_TOOLS:
            raise ToolRefusedError(f"{tool} is not an allowed read tool")
        for attempt in range(1, self._attempts + 1):
            try:
                return self._call(tool, arguments)
            except TransientError:
                if attempt == self._attempts:
                    raise
                self._sleep(self._backoff * 2 ** (attempt - 1))
        raise AssertionError("unreachable")

    def _write_once(self, tool: str, arguments: dict[str, Any]) -> WriteResult:
        if _FORBIDDEN.search(tool) or tool not in WRITE_TOOLS:
            raise ToolRefusedError(f"{tool} is not an allowed paper write tool")
        try:
            reply = self._call(tool, arguments)
        except Exception as exc:  # any failure after sending is an unknown outcome
            return WriteResult("uncertain", None, f"{type(exc).__name__}: {exc}"[:200])
        if not isinstance(reply, dict) or type(reply.get("ret_code")) is not int:
            return WriteResult("uncertain", None, "unrecognised reply")
        if reply["ret_code"] != 0:
            return WriteResult("rejected_by_broker", None, str(reply.get("ret_msg", ""))[:200])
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
            if abs(quantity * price - value) > max(0.01, abs(quantity) * 0.01):
                raise BrokerProtocolError(f"{symbol}: mv disagrees with qty x cur_price")
            if symbol in seen:
                raise BrokerProtocolError(f"{symbol} listed twice")
            seen.add(symbol)
            result.append(Position(symbol, quantity, price))
        return tuple(result)

    def cash(self) -> float:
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
        """This account's orders created on ``session`` (ET), every page."""

        start = datetime(session.year, session.month, session.day, tzinfo=ET)
        bounds = (int(start.timestamp() * 1e6), int((start + timedelta(days=1)).timestamp() * 1e6))
        result: list[BrokerOrder] = []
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
                order = self._order(_object(row, "order row"), session)
                if order is not None:
                    result.append(order)
            page = _object(payload, "order history").get("pagination")
            if not isinstance(page, dict) or page.get("has_more") is not True:
                return tuple(result)
            next_key = page.get("next_key")
            if not isinstance(next_key, str) or not next_key:
                raise BrokerProtocolError("has_more without a next_key")
        raise BrokerProtocolError(f"order history exceeds {MAX_PAGES} pages")

    @staticmethod
    def _order(row: dict[str, Any], session: date) -> BrokerOrder | None:
        created = datetime.fromtimestamp(_int(row.get("create_time"), "create_time") / 1e6, UTC)
        if created.astimezone(ET).date() != session:
            return None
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
        state = STATUS_CODES.get(_int(row.get("status"), "status"))
        if state is None:  # unverified code: classify from the economics, never guess
            state = (
                OrderState.FILLED
                if filled == quantity
                else OrderState.PARTIAL
                if filled
                else OrderState.UNKNOWN
            )
        elif state is OrderState.FILLED and filled != quantity:
            raise BrokerProtocolError("filled status with a partial cumulative fill")
        text = row.get("text") or ""
        if not isinstance(text, str) or not text.isprintable():
            raise BrokerProtocolError("order text must be printable")
        order_id = row.get("order_id")
        if order_id is None or not str(order_id).strip():
            raise BrokerProtocolError("order row without an order_id")
        return BrokerOrder(
            order_id=str(order_id),
            text=text,
            symbol=_symbol(row.get("symbol")),
            side=side,
            quantity=quantity,
            filled_quantity=filled,
            avg_fill_price=average,
            state=state,
        )

    def snapshot(self, session: date) -> BrokerState:
        """Positions, the session's orders and cash, for ``ReconGuard.check``."""

        return BrokerState(
            account=self.acc_id,
            positions=self.positions(),
            orders=self.orders(session),
            cash=self.cash(),
            observed_at=self._clock(),
        )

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
            if type(value) is not str or not _DECIMAL.fullmatch(value) or float(value) <= 0:
                raise ToolRefusedError(f"{key} must be a positive decimal string")
        return self._write_once("sim_trade_input_order", args)

    def cancel_order(self, order_id: str) -> WriteResult:
        """Cancel one order on this paper account. Never retried."""

        if not str(order_id).strip():
            raise ToolRefusedError("order_id is required")
        args = {"acc_id": self.acc_id, "market": self.market, "order_id": str(order_id)}
        return self._write_once("sim_trade_cancel_order", args)


__all__: Sequence[str] = [
    "READ_TOOLS",
    "WRITE_TOOLS",
    "AdapterError",
    "BrokerProtocolError",
    "MoomooPaperAdapter",
    "ToolRefusedError",
    "TransientError",
    "WriteResult",
]

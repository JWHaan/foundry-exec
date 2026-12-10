"""An in-memory stand-in for the Moomoo MCP paper-trading tools.

It speaks the same wire shapes the adapter parses (``ret_code``/``data``, decimal
strings, microsecond order timestamps, millisecond quote timestamps) and simulates the
behaviours that matter for safety:

* marketable limit orders fill at once at the touch, and the broker charges $0.99 per
  filled order without reporting it on the order row; other limits rest (status 2);
* shorts the broker refuses before creating any order (``refuse_shorts``), or a one-shot
  refusal of the next order (``refuse_next``);
* a placement that reaches the broker but whose reply is lost (``lose_reply`` per
  symbol, raising ``TimeoutError``; or ``lose_next`` with a kind from
  ``LOST_REPLY_KINDS``, including ``error_after_create``: the order exists, then the
  reply is ``ret_code -1`` with a timeout message, as Moomoo answers every error);
* overnight short financing booked straight to cash (``charge_financing``);
* an order nobody authorised (``inject_order``);
* status codes the adapter does not know (``set_status``), a failed read
  (``fail_next_read``, a ``ret_code -1`` reply) and a transport that raises on a read
  (``raise_next_read``);
* quotes that stopped updating (``quote_age``), and paged order history
  (``page_size`` rows per page, with a ``pagination`` block).

Money is ``Decimal`` throughout; floats passed in are converted through ``str``.
Every tool call is recorded in ``calls``, including tools the fake does not implement
(they answer ``ret_code -1``), so tests can assert which tools were ever called.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

FEE_PER_ORDER = Decimal("0.99")
WORKING, FILLED, CANCELLED = 2, 4, 5
#: Unverified codes this fake uses; the adapter classifies them from fills.
PARTIAL, REJECTED, MYSTERY = 11, 7, 99
LOST_REPLY_KINDS = ("timeout", "transient", "garbled", "no_order_id", "error_after_create")
READ_TOOLS = (
    "sim_trade_account_list",
    "sim_trade_position_list",
    "sim_trade_cash_info",
    "sim_trade_history_order_list",
    "quote_market_snapshot",
)


def _d(value: object) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _s(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


@dataclass
class FakeMoomoo:
    acc_id: str
    clock: Callable[[], datetime]
    cash: Any
    quotes: dict[str, tuple[Any, Any]]  # symbol -> (bid, ask)
    positions: dict[str, Any] = field(default_factory=dict)
    refuse_shorts: set[str] = field(default_factory=set)
    lose_reply: set[str] = field(default_factory=set)
    orders: list[dict[str, Any]] = field(default_factory=list)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    lose_next: str | None = None
    refuse_next: bool = False
    fail_next_read: bool = False
    raise_next_read: BaseException | None = None
    quote_age: dict[str, timedelta] = field(default_factory=dict)
    page_size: int | None = None  # None: the page size the adapter asks for
    _next_id: int = 3_146_970

    def __post_init__(self) -> None:
        self.cash = _d(self.cash)
        self.quotes = {s: (_d(b), _d(a)) for s, (b, a) in self.quotes.items()}
        self.positions = {s: _d(q) for s, q in self.positions.items()}

    # -- the MCP surface --------------------------------------------------------

    def __call__(self, tool: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((tool, dict(arguments)))
        if tool in READ_TOOLS and self.fail_next_read:
            self.fail_next_read = False
            return {"ret_code": -1, "ret_msg": "service unavailable"}
        if tool in READ_TOOLS and self.raise_next_read is not None:
            error, self.raise_next_read = self.raise_next_read, None
            raise error
        handler = getattr(self, "_" + tool, None)
        if handler is None:
            return {"ret_code": -1, "ret_msg": f"unknown tool {tool}"}
        return handler(arguments)

    def _ok(self, data: dict[str, Any]) -> dict[str, Any]:
        return {"ret_code": 0, "ret_msg": "success", "data": data}

    def _sim_trade_account_list(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._ok({"accounts": [{"account_id": self.acc_id, "market_id": 100}]})

    def _mark(self, symbol: str) -> Decimal:
        bid, ask = self.quotes[symbol]
        return (bid + ask) / 2

    def _sim_trade_position_list(self, _: dict[str, Any]) -> dict[str, Any]:
        rows = [
            {
                "symbol": symbol,
                "qty": _s(qty),
                "cur_price": _s(self._mark(symbol)),
                "mv": _s(qty * self._mark(symbol)),
                "pstn_type": 1 if qty < 0 else 0,
            }
            for symbol, qty in sorted(self.positions.items())
            if qty != 0
        ]
        return self._ok({"positions": rows})

    def _sim_trade_cash_info(self, _: dict[str, Any]) -> dict[str, Any]:
        long_mv = sum((q * self._mark(s) for s, q in self.positions.items() if q > 0), Decimal(0))
        short_mv = sum((q * self._mark(s) for s, q in self.positions.items() if q < 0), Decimal(0))
        return self._ok(
            {
                "total_asset": _s(self.cash + long_mv + short_mv),
                "long_mv": _s(long_mv),
                "short_mv": _s(short_mv),
            }
        )

    def _sim_trade_history_order_list(self, args: dict[str, Any]) -> dict[str, Any]:
        rows = [o for o in self.orders if args["time_begin"] <= o["create_time"] < args["time_end"]]
        size = self.page_size or int(args.get("page_size", 50))
        start = int(args.get("next_key", "0"))
        page = rows[start : start + size]
        more = start + size < len(rows)
        reply = self._ok({"orders": [dict(r) for r in page]})
        reply["pagination"] = {"has_more": more, "next_key": str(start + size) if more else ""}
        return reply

    def _quote_market_snapshot(self, args: dict[str, Any]) -> dict[str, Any]:
        now = self.clock()
        rows = []
        for code in args["code_list"]:
            symbol = code.removeprefix("US.")
            if symbol in self.quotes:
                stamp = int((now - self.quote_age.get(symbol, timedelta(0))).timestamp() * 1000)
                bid, ask = self.quotes[symbol]
                rows.append(
                    {
                        "code": code,
                        "bid_price": float(bid),
                        "ask_price": float(ask),
                        "update_time": stamp,
                        "suspension": False,
                    }
                )
        return self._ok({"snapshot_list": rows})

    def _sim_trade_input_order(self, args: dict[str, Any]) -> Any:
        symbol = args["symbol"].removeprefix("US.")
        side, qty, limit = args["order_side"], Decimal(args["qty"]), Decimal(args["price"])
        if self.refuse_next or (
            side == 2 and symbol in self.refuse_shorts and self.positions.get(symbol, 0) <= 0
        ):
            self.refuse_next = False
            return {"ret_code": -1, "ret_msg": "backend business error"}
        row = self._new_order(args["text"], symbol, side, qty, limit)
        bid, ask = self.quotes[symbol]
        if (side == 1 and limit >= ask) or (side == 2 and limit <= bid):
            self.fill(row["order_id"], price=ask if side == 1 else bid)
        lost, self.lose_next = self.lose_next, None
        if symbol in self.lose_reply or lost == "timeout":
            raise TimeoutError("reply lost after the order reached the broker")
        if lost == "transient":
            raise ConnectionResetError("connection reset by peer")
        if lost == "garbled":
            return "<<truncated>>"
        if lost == "no_order_id":
            return self._ok({})
        if lost == "error_after_create":
            return {"ret_code": -1, "ret_msg": "Request timeout"}
        return self._ok({"order_id": row["order_id"]})

    def _sim_trade_cancel_order(self, args: dict[str, Any]) -> dict[str, Any]:
        if args.get("acc_id") != self.acc_id:
            return {"ret_code": -1, "ret_msg": "account mismatch"}
        for row in self.orders:
            if row["order_id"] == args["order_id"]:
                if row["status"] not in (WORKING, PARTIAL):
                    return {"ret_code": -1, "ret_msg": "order cannot be cancelled"}
                row["status"] = CANCELLED
                return self._ok({"order_id": row["order_id"]})
        return {"ret_code": -1, "ret_msg": "order not found"}

    # -- book controls ----------------------------------------------------------

    def _new_order(
        self, text: str, symbol: str, side: int, qty: Decimal, limit: Decimal
    ) -> dict[str, Any]:
        row = {
            "order_id": str(self._next_id),
            "text": text,
            "symbol": symbol,
            "side": side,
            "qty": _s(qty),
            "price": _s(limit),
            "cum_qty": "0",
            "avg_fill_price": "0",
            "status": WORKING,
            "create_time": int(self.clock().timestamp() * 1e6),
        }
        self._next_id += 1
        self.orders.append(row)
        return row

    def row(self, order_id: str) -> dict[str, Any]:
        for row in self.orders:
            if row["order_id"] == order_id:
                return row
        raise KeyError(order_id)

    def fill(
        self, order_id: str, qty: Decimal | None = None, *, price: Decimal | None = None
    ) -> None:
        """Fill up to ``qty`` cumulative shares (default all) at ``price`` (default the
        limit). Moves position and cash; charges the unreported fee on the first fill."""

        row = self.row(order_id)
        total = Decimal(row["qty"])
        target = total if qty is None else Decimal(qty)
        delta = target - Decimal(row["cum_qty"])
        at = price if price is not None else Decimal(row["price"])
        if delta > 0:
            sign = 1 if row["side"] == 1 else -1
            first = Decimal(row["cum_qty"]) == 0
            symbol = row["symbol"]
            self.positions[symbol] = self.positions.get(symbol, Decimal(0)) + sign * delta
            self.cash -= sign * delta * at + (FEE_PER_ORDER if first else Decimal(0))
            row["cum_qty"], row["avg_fill_price"] = _s(target), _s(at)
        row["status"] = FILLED if target == total else PARTIAL

    def reject(self, order_id: str) -> None:
        self.row(order_id)["status"] = REJECTED

    def set_status(self, order_id: str, code: int) -> None:
        self.row(order_id)["status"] = code

    def tool_calls(self, tool: str) -> int:
        return sum(1 for name, _ in self.calls if name == tool)

    # -- scenario controls ------------------------------------------------------

    def charge_financing(self, annual_rate: float, days: int) -> Decimal:
        short = sum(
            (abs(q) * self._mark(s) for s, q in self.positions.items() if q < 0), Decimal(0)
        )
        charge = (short * _d(annual_rate) * days / 365).quantize(Decimal("0.01"))
        self.cash -= charge
        return charge

    def inject_order(self, symbol: str, qty: Any) -> str:
        """An order placed outside the system (another app, a person, a bug)."""

        row = self._new_order("", symbol, 1, _d(qty), Decimal("1"))
        return str(row["order_id"])

"""An in-memory stand-in for the Moomoo MCP paper-trading tools.

It speaks the same wire shapes the adapter parses (``ret_code``/``data``, decimal
strings, microsecond timestamps) and simulates the behaviours that matter for safety:

* marketable limit orders fill at once at the touch, and the broker charges $0.99 per
  filled order without reporting it on the order row;
* shorts the broker refuses before creating any order (``refuse_shorts``);
* a placement that reaches the broker but whose reply is lost (``lose_reply``);
* overnight short financing booked straight to cash (``charge_financing``);
* an order nobody authorised (``inject_order``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

FEE_PER_ORDER = 0.99


def _s(value: float) -> str:
    return format(round(value, 6), "f").rstrip("0").rstrip(".") or "0"


@dataclass
class FakeMoomoo:
    acc_id: str
    clock: Callable[[], datetime]
    cash: float
    quotes: dict[str, tuple[float, float]]  # symbol -> (bid, ask)
    positions: dict[str, float] = field(default_factory=dict)
    refuse_shorts: set[str] = field(default_factory=set)
    lose_reply: set[str] = field(default_factory=set)
    orders: list[dict[str, Any]] = field(default_factory=list)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    _next_id: int = 3_146_970

    # -- the MCP surface --------------------------------------------------------

    def __call__(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((tool, dict(arguments)))
        handler = getattr(self, "_" + tool, None)
        if handler is None:
            return {"ret_code": -1, "ret_msg": f"unknown tool {tool}"}
        return handler(arguments)

    def _ok(self, data: dict[str, Any]) -> dict[str, Any]:
        return {"ret_code": 0, "ret_msg": "success", "data": data}

    def _sim_trade_account_list(self, _: dict[str, Any]) -> dict[str, Any]:
        return self._ok({"accounts": [{"account_id": self.acc_id, "market_id": 100}]})

    def _mark(self, symbol: str) -> float:
        bid, ask = self.quotes[symbol]
        return round((bid + ask) / 2, 4)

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
        ]
        return self._ok({"positions": rows})

    def _sim_trade_cash_info(self, _: dict[str, Any]) -> dict[str, Any]:
        long_mv = sum(q * self._mark(s) for s, q in self.positions.items() if q > 0)
        short_mv = sum(q * self._mark(s) for s, q in self.positions.items() if q < 0)
        return self._ok(
            {
                "total_asset": _s(self.cash + long_mv + short_mv),
                "long_mv": _s(long_mv),
                "short_mv": _s(short_mv),
            }
        )

    def _sim_trade_history_order_list(self, args: dict[str, Any]) -> dict[str, Any]:
        rows = [o for o in self.orders if args["time_begin"] <= o["create_time"] < args["time_end"]]
        return self._ok({"orders": rows})

    def _sim_trade_input_order(self, args: dict[str, Any]) -> dict[str, Any]:
        symbol = args["symbol"].removeprefix("US.")
        side, qty, limit = args["order_side"], float(args["qty"]), float(args["price"])
        if side == 2 and symbol in self.refuse_shorts and self.positions.get(symbol, 0) <= 0:
            return {"ret_code": -1, "ret_msg": "backend business error"}
        order_id = str(self._next_id)
        self._next_id += 1
        bid, ask = self.quotes[symbol]
        fills = (side == 1 and limit >= ask) or (side == 2 and limit <= bid)
        price = ask if side == 1 else bid
        row = {
            "order_id": order_id,
            "text": args["text"],
            "symbol": symbol,
            "side": side,
            "qty": args["qty"],
            "cum_qty": args["qty"] if fills else "0",
            "avg_fill_price": _s(price) if fills else "0",
            "status": 4 if fills else 2,
            "create_time": int(self.clock().timestamp() * 1e6),
        }
        self.orders.append(row)
        if fills:
            sign = 1 if side == 1 else -1
            self.positions[symbol] = self.positions.get(symbol, 0) + sign * qty
            self.cash -= sign * qty * price + FEE_PER_ORDER
        if symbol in self.lose_reply:
            raise TimeoutError("reply lost after the order reached the broker")
        return self._ok({"order_id": order_id})

    # -- scenario controls ------------------------------------------------------

    def charge_financing(self, annual_rate: float, days: int) -> float:
        short = sum(abs(q) * self._mark(s) for s, q in self.positions.items() if q < 0)
        charge = round(short * annual_rate * days / 365, 2)
        self.cash -= charge
        return charge

    def inject_order(self, symbol: str, qty: float) -> None:
        """An order placed outside the system (another app, a person, a bug)."""

        self.orders.append(
            {
                "order_id": str(self._next_id),
                "text": "",
                "symbol": symbol,
                "side": 1,
                "qty": _s(qty),
                "cum_qty": "0",
                "avg_fill_price": "0",
                "status": 2,
                "create_time": int(self.clock().timestamp() * 1e6),
            }
        )
        self._next_id += 1

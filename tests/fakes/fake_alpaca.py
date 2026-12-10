"""An in-process stand-in for Alpaca's paper trading v2 REST API (and the quotes
endpoint of the data API), used as the adapter's ``transport``.

It speaks the documented JSON shapes (``/v2/account``, ``/v2/positions``, ``/v2/orders``
with ``after``/``until`` filtering, ``DELETE /v2/orders/{id}``,
``/v2/stocks/quotes/latest``), round-trips every reply through ``json`` like the wire
would, and refuses any host other than the paper and data hosts.

Behaviour: marketable limit orders fill at once at the touch; other limits rest as
``new`` until ``fill``, ``cancel`` or ``reject``. Faults, all one-shot unless noted:

* ``next_post``: replace the next POST reply; NO order is created (a refusal, or an
  error before the order reached the book).
* ``lose_next``: the next POST creates the order, then the reply is replaced by a kind
  from ``LOST_REPLY_KINDS``.
* ``fail_next_get``: the next GET answers HTTP 500.
* ``foreign_order``, ``set_status``, ``fill``, ``reject``: act on the book directly.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from foundry_exec.adapters.alpaca import DATA_HOST, TRADING_HOST

#: What ``lose_next`` can turn a reply into, once the order exists.
LOST_REPLY_KINDS = ("timeout", "http_500", "http_504", "garbled", "unexpected_body")
OPEN = ("new", "accepted", "partially_filled", "pending_new")
#: Statuses Alpaca's ``status=closed`` filter returns; anything else counts as open.
CLOSED = ("filled", "canceled", "expired", "rejected", "replaced", "done_for_day")


def _zulu(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_zulu(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class FakeAlpaca:
    """Enough of the paper API to run sessions. Call it like a ``Transport``."""

    def __init__(
        self,
        clock: Callable[[], datetime],
        *,
        key: str = "key",
        secret: str = "secret",
        cash: Decimal = Decimal("100000"),
    ) -> None:
        self.clock = clock
        self.key, self.secret = key, secret
        self.cash = Decimal(cash)
        self.positions: dict[str, Decimal] = {}
        self.orders: list[dict[str, Any]] = []
        self.quotes: dict[str, tuple[Any, Any]] = {
            "AAA": (Decimal("49.98"), Decimal("50.02")),
            "BBB": (Decimal("119.95"), Decimal("120.05")),
        }
        #: symbol -> how old the quote is reported (it stopped updating).
        self.quote_age: dict[str, timedelta] = {}
        self.requests: list[tuple[str, str]] = []
        self.next_post: tuple[int, Any] | Exception | None = None
        self.lose_next: str | None = None
        self.refuse_next = False
        self.fail_next_get = False
        self._seq = 0

    # -- transport --------------------------------------------------------------------

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, Any]:
        assert headers["APCA-API-KEY-ID"] == self.key, "wrong key id"
        assert headers["APCA-API-SECRET-KEY"] == self.secret, "wrong secret"
        self.requests.append((method, url))
        parsed = urllib.parse.urlparse(url)
        host = f"{parsed.scheme}://{parsed.netloc}"
        assert host in (TRADING_HOST, DATA_HOST), f"unexpected host {host}"
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        if method == "GET" and self.fail_next_get:
            self.fail_next_get = False
            return 500, {"message": "internal server error"}
        status, payload = self._route(method, host, parsed.path, query, body)
        if isinstance(payload, str):  # a non-JSON body, as urllib_transport returns it
            return status, payload
        return status, json.loads(json.dumps(payload))

    def _route(
        self, method: str, host: str, path: str, query: dict[str, str], body: bytes | None
    ) -> tuple[int, Any]:
        if host == DATA_HOST:
            if method == "GET" and path == "/v2/stocks/quotes/latest":
                return 200, self._latest_quotes(query["symbols"].split(","))
            return 404, {"message": "not found"}
        if method == "GET" and path == "/v2/account":
            return 200, {
                "id": "uuid-1",
                "account_number": "PA123",
                "status": "ACTIVE",
                "cash": str(self.cash),
                "trading_blocked": False,
                "account_blocked": False,
            }
        if method == "GET" and path == "/v2/positions":
            return 200, [self._position_row(s, q) for s, q in sorted(self.positions.items()) if q]
        if method == "GET" and path == "/v2/orders":
            return 200, self._list_orders(query)
        if method == "POST" and path == "/v2/orders":
            return self._post_order(json.loads(body or b"{}"))
        if method == "DELETE" and path.startswith("/v2/orders/"):
            return self._cancel(urllib.parse.unquote(path.removeprefix("/v2/orders/")))
        return 404, {"message": "not found"}

    # -- endpoints --------------------------------------------------------------------

    def _latest_quotes(self, symbols: list[str]) -> dict[str, Any]:
        now = self.clock()

        def number(value: Any) -> Any:
            return float(value) if isinstance(value, Decimal) else value

        def stamp(symbol: str) -> str:
            return _zulu(now - self.quote_age.get(symbol, timedelta(0)))

        return {
            "quotes": {
                s: {"bp": number(b), "ap": number(a), "bs": 1, "as": 1, "t": stamp(s)}
                for s, (b, a) in self.quotes.items()
                if s in symbols
            }
        }

    def _mark(self, symbol: str) -> Decimal:
        bid, ask = self.quotes[symbol]
        return (Decimal(str(bid)) + Decimal(str(ask))) / 2

    def _position_row(self, symbol: str, qty: Decimal) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "qty": str(qty),
            "side": "long" if qty > 0 else "short",
            "current_price": str(self._mark(symbol)),
            "asset_class": "us_equity",
        }

    def _list_orders(self, query: dict[str, str]) -> list[dict[str, Any]]:
        after = _parse_zulu(query["after"]) if "after" in query else None
        until = _parse_zulu(query["until"]) if "until" in query else None
        wanted = query.get("status", "open")  # Alpaca's default is open orders only
        rows = []
        for row in self.orders:
            if wanted == "open" and row["status"] in CLOSED:
                continue
            if wanted == "closed" and row["status"] not in CLOSED:
                continue
            stamp = row.get("submitted_at")
            if stamp is not None:
                submitted = _parse_zulu(stamp)
                if (after and submitted <= after) or (until and submitted >= until):
                    continue
            rows.append(row)
        return rows

    def _post_order(self, order: dict[str, Any]) -> tuple[int, Any]:
        if isinstance(self.next_post, Exception):
            err, self.next_post = self.next_post, None
            raise err
        if self.next_post is not None:
            reply, self.next_post = self.next_post, None
            return reply
        if self.refuse_next:
            self.refuse_next = False
            return 403, {"code": 40310000, "message": "insufficient buying power"}
        if order["symbol"] not in self.quotes:
            return 422, {"message": f"asset {order['symbol']} not found"}
        row = self._new_order(
            symbol=order["symbol"],
            side=order["side"],
            qty=Decimal(order["qty"]),
            limit=Decimal(order["limit_price"]),
            client_order_id=order["client_order_id"],
        )
        bid, ask = (Decimal(str(x)) for x in self.quotes[order["symbol"]])
        limit = Decimal(order["limit_price"])
        buy = order["side"] == "buy"
        if (buy and limit >= ask) or (not buy and limit <= bid):
            self.fill(row["id"], price=ask if buy else bid)
        lost, self.lose_next = self.lose_next, None
        if lost == "timeout":
            raise TimeoutError("The read operation timed out")
        if lost == "http_500":
            return 500, {"message": "internal server error"}
        if lost == "http_504":
            return 504, "<html><body>504 Gateway Time-out</body></html>"
        if lost == "garbled":
            return 200, '{"id": "ord-'
        if lost == "unexpected_body":
            return 200, {"unexpected": True}
        return 200, dict(row)

    def _cancel(self, order_id: str) -> tuple[int, Any]:
        for row in self.orders:
            if row["id"] == order_id:
                if row["status"] not in OPEN:
                    return 422, {"message": f"order is {row['status']}"}
                row["status"] = "canceled"
                return 204, None
        return 404, {"message": "order not found"}

    # -- book controls ----------------------------------------------------------------

    def _new_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        limit: Decimal | None,
        client_order_id: str,
    ) -> dict[str, Any]:
        self._seq += 1
        row: dict[str, Any] = {
            "id": f"ord-{self._seq}",
            "client_order_id": client_order_id,
            "symbol": symbol,
            "side": side,
            "qty": str(qty),
            "filled_qty": "0",
            "filled_avg_price": None,
            "limit_price": None if limit is None else str(limit),
            "status": "new",
            "asset_class": "us_equity",
            "time_in_force": "day",
            "type": "limit",
            "submitted_at": _zulu(self.clock()),
        }
        self.orders.append(row)
        return row

    def row(self, order_id: str) -> dict[str, Any]:
        for row in self.orders:
            if row["id"] == order_id:
                return row
        raise KeyError(order_id)

    def fill(
        self, order_id: str, qty: Decimal | None = None, *, price: Decimal | None = None
    ) -> None:
        """Fill up to ``qty`` cumulative shares (default all) at ``price`` (default the
        limit). Moves position and cash."""

        row = self.row(order_id)
        total = Decimal(row["qty"])
        target = total if qty is None else Decimal(qty)
        already = Decimal(row["filled_qty"])
        delta = target - already
        at = price if price is not None else Decimal(row["limit_price"])
        if delta > 0:
            sign = 1 if row["side"] == "buy" else -1
            self.positions[row["symbol"]] = self.positions.get(row["symbol"], Decimal(0)) + (
                sign * delta
            )
            self.cash -= sign * delta * at
            row["filled_avg_price"] = str(at)
            row["filled_qty"] = str(target)
        row["status"] = "filled" if target == total else "partially_filled"

    def reject(self, order_id: str) -> None:
        self.row(order_id)["status"] = "rejected"

    def set_status(self, order_id: str, status: str) -> None:
        self.row(order_id)["status"] = status

    def foreign_order(self, symbol: str, qty: int) -> str:
        """An order placed outside the engine (dashboard, another app). Alpaca gives
        every order a client order id, so it carries one: just not ours."""

        row = self._new_order(
            symbol=symbol,
            side="buy",
            qty=Decimal(qty),
            limit=Decimal("1.00"),
            client_order_id=f"web-{self._seq + 1}",
        )
        return str(row["id"])

    def post_requests(self) -> int:
        return sum(1 for m, u in self.requests if m == "POST" and u.endswith("/v2/orders"))

    def delete_requests(self) -> int:
        return sum(1 for m, _ in self.requests if m == "DELETE")

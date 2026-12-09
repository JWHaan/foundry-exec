"""Alpaca **paper** trading over REST. Standard library only.

    export APCA_API_KEY_ID=...        # paper keys from app.alpaca.markets
    export APCA_API_SECRET_KEY=...
    broker = AlpacaPaperBroker.from_env()

Paper only, by construction: the trading host is fixed to ``paper-api.alpaca.markets``
and cannot be overridden. Orders are marketable limits, ``time_in_force=day``, with
``client_order_id`` set to the intent id so reconciliation can match them.

Placement never retries. A 403/422 is a definitive refusal (no order exists); anything
else unclear (timeout, 5xx, unexpected body) is reported ``UNCERTAIN`` and left for
reconciliation, which finds the order by its client order id if it exists.

Response fields used here follow Alpaca's documented v2 API (``/v2/account``,
``/v2/positions``, ``/v2/orders``, ``/v2/stocks/quotes/latest``). They are exercised by
recorded-shape tests, not yet against a live paper account: run ``foundry-exec check``
before trusting it.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from foundry_exec.core.recon import ET, BrokerOrder, BrokerState, OrderState, Position, Side
from foundry_exec.core.gate import PricedOrder, Quote, Status, SubmitResult

from foundry_exec.broker import BrokerError

TRADING_HOST = "https://paper-api.alpaca.markets"
DATA_HOST = "https://data.alpaca.markets"

#: (status, parsed JSON or None). Raise on transport failure (no reply).
Transport = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, Any]]

_STATES = {
    "new": OrderState.WORKING, "accepted": OrderState.WORKING,
    "pending_new": OrderState.WORKING, "accepted_for_bidding": OrderState.WORKING,
    "held": OrderState.WORKING, "pending_cancel": OrderState.WORKING,
    "pending_replace": OrderState.WORKING, "replaced": OrderState.CANCELLED,
    "partially_filled": OrderState.PARTIAL, "filled": OrderState.FILLED,
    "done_for_day": OrderState.CANCELLED, "canceled": OrderState.CANCELLED,
    "expired": OrderState.CANCELLED, "stopped": OrderState.WORKING,
    "rejected": OrderState.REJECTED, "suspended": OrderState.WORKING,
    "calculated": OrderState.WORKING,
}  # fmt: skip


def urllib_transport(timeout: float = 15.0) -> Transport:
    def send(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> tuple[int, Any]:
        request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                return err.code, json.loads(raw) if raw else None
            except ValueError:
                return err.code, None

    return send


def _num(value: object, name: str) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise BrokerError(f"{name}: not a number ({value!r})") from exc
    return number


@dataclass
class AlpacaPaperBroker:
    key_id: str
    secret_key: str
    transport: Transport = field(default_factory=urllib_transport)
    feed: str = "iex"  # free market-data feed; "sip" needs a subscription
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    account_id: str = field(default="", init=False)

    @classmethod
    def from_env(cls, **kwargs: Any) -> AlpacaPaperBroker:
        key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise BrokerError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY (paper keys)")
        return cls(key, secret, **kwargs)

    def __post_init__(self) -> None:
        account = self._get(TRADING_HOST + "/v2/account")
        if not isinstance(account, dict) or not account.get("id"):
            raise BrokerError("unexpected /v2/account response")
        if account.get("trading_blocked") or account.get("account_blocked"):
            raise BrokerError("Alpaca reports this account as blocked")
        self.account_id = str(account.get("account_number") or account["id"])

    # -- http -----------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": self.key_id,
            "APCA-API-SECRET-KEY": self.secret_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _get(self, url: str) -> Any:
        try:
            status, data = self.transport("GET", url, self._headers(), None)
        except Exception as exc:
            raise BrokerError(f"GET {url.split('?')[0]} failed: {exc}") from exc
        if status != 200:
            raise BrokerError(f"GET {url.split('?')[0]} -> HTTP {status}: {data}")
        return data

    # -- Broker protocol ------------------------------------------------------------

    def snapshot(self, session: date) -> BrokerState:
        account = self._get(TRADING_HOST + "/v2/account")
        positions = self._get(TRADING_HOST + "/v2/positions")
        start = datetime.combine(session, time(0, 0), ET).astimezone(UTC)
        query = urllib.parse.urlencode({
            "status": "all", "limit": 500, "direction": "asc", "nested": "false",
            "after": (start - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
            "until": (start + timedelta(days=1)).isoformat().replace("+00:00", "Z"),
        })  # fmt: skip
        orders = self._get(TRADING_HOST + "/v2/orders?" + query)
        if not isinstance(positions, list) or not isinstance(orders, list):
            raise BrokerError("unexpected positions/orders response")
        if len(orders) >= 500:
            raise BrokerError("500+ orders in one session: refusing a truncated snapshot")
        parsed_orders = []
        for o in orders:
            if o.get("asset_class") not in (None, "us_equity"):
                continue
            filled = _num(o.get("filled_qty") or 0, "filled_qty")
            avg = o.get("filled_avg_price")
            parsed_orders.append(
                BrokerOrder(
                    order_id=str(o["id"]),
                    text=str(o.get("client_order_id") or ""),
                    symbol=str(o["symbol"]),
                    side=Side.BUY if o.get("side") == "buy" else Side.SELL,
                    quantity=_num(o.get("qty"), "qty"),
                    filled_quantity=filled,
                    avg_fill_price=_num(avg, "filled_avg_price") if avg is not None else None,
                    state=_STATES.get(str(o.get("status")), OrderState.UNKNOWN),
                )
            )
        return BrokerState(
            account=self.account_id,
            positions=tuple(
                Position(str(p["symbol"]), _num(p["qty"], "qty"),
                         _num(p.get("current_price") or 0, "current_price"))
                for p in positions if p.get("asset_class") in (None, "us_equity")
            ),  # fmt: skip
            orders=tuple(parsed_orders),
            cash=_num(account.get("cash"), "cash"),
            observed_at=self.clock(),
        )

    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]:
        wanted = sorted(set(symbols))
        if not wanted:
            return {}
        query = urllib.parse.urlencode({"symbols": ",".join(wanted), "feed": self.feed})
        data = self._get(DATA_HOST + "/v2/stocks/quotes/latest?" + query)
        out: dict[str, Quote] = {}
        for symbol, q in (data or {}).get("quotes", {}).items():
            try:
                bid, ask = float(q["bp"]), float(q["ap"])
                as_of = datetime.fromisoformat(str(q["t"]).replace("Z", "+00:00")[:32])
            except (KeyError, TypeError, ValueError):
                continue  # omit rather than guess; the gate withholds the order
            out[symbol] = Quote(bid, ask, as_of)
        return out

    def place(self, order: PricedOrder) -> SubmitResult:
        intent = order.intent
        body = json.dumps({
            "symbol": intent.symbol, "qty": str(intent.quantity),
            "side": "buy" if intent.side.value == "BUY" else "sell",
            "type": "limit", "time_in_force": "day", "limit_price": order.limit_price,
            "client_order_id": intent.intent_id,
        }).encode()  # fmt: skip
        try:
            status, data = self.transport("POST", TRADING_HOST + "/v2/orders", self._headers(), body)
        except Exception as exc:  # no reply: it may have reached the broker
            return SubmitResult(Status.UNCERTAIN, None, f"{type(exc).__name__}: {exc}")
        if status == 200 and isinstance(data, dict) and data.get("id"):
            if data.get("client_order_id") not in (None, intent.intent_id):
                return SubmitResult(Status.UNCERTAIN, None, "reply client_order_id mismatch")
            return SubmitResult(Status.SUBMITTED, str(data["id"]), str(data.get("status", "")))
        if status in (403, 422):
            message = data.get("message", "") if isinstance(data, dict) else ""
            return SubmitResult(Status.REJECTED_BY_BROKER, None, f"HTTP {status}: {message}")
        return SubmitResult(Status.UNCERTAIN, None, f"HTTP {status}")


__all__ = ["AlpacaPaperBroker", "urllib_transport"]

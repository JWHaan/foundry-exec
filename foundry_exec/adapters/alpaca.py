"""Alpaca **paper** trading over REST. Standard library only.

    export APCA_API_KEY_ID=...        # paper keys from app.alpaca.markets
    export APCA_API_SECRET_KEY=...
    broker = AlpacaPaperBroker.from_env()

Paper only, by construction:

* The trading host is the constant ``TRADING_HOST`` (``https://paper-api.alpaca.markets``).
  The constructor has no host or URL parameter, and every request is checked against
  the two fixed hosts before it is sent.
* Keys that look like live keys (Alpaca live key ids start with ``AK``; paper ones with
  ``PK``) are refused, and so is an ``APCA_API_BASE_URL`` that names any other host.

Orders are limit orders, ``time_in_force=day``, with ``client_order_id`` set to the
intent id so reconciliation can match them. Placement and cancellation are sent once and
never retried. A 403 or 422 on placement is a definitive refusal (no order exists),
except a complaint about the ``client_order_id``: that tag is already in use, so an
order with it may exist. That case, and anything else unclear (no reply, timeout, 5xx,
unexpected body), is ``UNCERTAIN`` and left for reconciliation, which finds the order by
its client order id if it exists.

``snapshot`` brackets the account and position reads between two order reads and only
returns when the orders did not change in between, so positions, cash and orders
describe the same moment. Every order of the session is reported, whatever its asset
class or tag, and so is every order still open from an earlier day (``status=open``),
so an order placed outside this engine is seen (and halts it) whenever it was created.

Use a dedicated paper account: anything else trading in it shows up as a break.

Response fields follow Alpaca's documented v2 API (``/v2/account``, ``/v2/positions``,
``/v2/orders``, ``/v2/stocks/quotes/latest``). They are exercised against an in-process
fake server and the broker conformance suite, NOT yet against a real paper account: run
``foundry-exec check`` before trusting it.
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
from decimal import Decimal, InvalidOperation
from typing import Any

from foundry_exec.core.broker import BrokerError
from foundry_exec.core.calendar import ET
from foundry_exec.core.status import classify_status
from foundry_exec.core.types import (
    BrokerOrder,
    BrokerSnapshot,
    OrderState,
    Position,
    PricedOrder,
    Quote,
    Side,
    SubmitResult,
    system_clock,
)
from foundry_exec.core.types import SubmitStatus as Status

#: The only trading host this adapter talks to. Not configurable.
TRADING_HOST = "https://paper-api.alpaca.markets"
#: Market data (quotes). Read only.
DATA_HOST = "https://data.alpaca.markets"
ALLOWED_HOSTS = (TRADING_HOST, DATA_HOST)
#: Alpaca live key ids start with this prefix; paper key ids start with ``PK``.
LIVE_KEY_PREFIX = "AK"
FEEDS = frozenset({"iex", "sip", "delayed_sip"})
#: Alpaca's page limit for ``GET /v2/orders``. A full page means we may be missing some.
ORDER_PAGE_LIMIT = 500
#: How many times ``snapshot`` re-reads when orders change during the read.
SNAPSHOT_ATTEMPTS = 3

#: ``(method, url, headers, body) -> (HTTP status, parsed JSON or None)``.
#: Raise on transport failure (no reply). Return a non-JSON body as ``str``.
Transport = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, Any]]

#: Alpaca's documented order statuses. Anything else is classified from the fills.
STATUS_MAP: Mapping[str, OrderState] = {
    "new": OrderState.WORKING,
    "accepted": OrderState.WORKING,
    "pending_new": OrderState.WORKING,
    "accepted_for_bidding": OrderState.WORKING,
    "held": OrderState.WORKING,
    "pending_cancel": OrderState.WORKING,
    "pending_replace": OrderState.WORKING,
    "stopped": OrderState.WORKING,
    "suspended": OrderState.WORKING,
    # "calculated" (done for the day, settlement pending) is deliberately absent: it is
    # classified from the fill quantities, so a fully filled order is FILLED.
    "partially_filled": OrderState.PARTIAL,
    "filled": OrderState.FILLED,
    "replaced": OrderState.CANCELLED,
    "done_for_day": OrderState.CANCELLED,
    "canceled": OrderState.CANCELLED,
    "expired": OrderState.CANCELLED,
    "rejected": OrderState.REJECTED,
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: a 3xx comes back as an HTTP error status instead, so a
    request can only ever reach the URL it was built for."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def urllib_transport(timeout: float = 15.0) -> Transport:
    """The default transport: one ``urllib`` request, no retries, no redirects."""

    opener = urllib.request.build_opener(_NoRedirect)

    def send(
        method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, Any]:
        _check_host(url)
        request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))  # noqa: S310
        try:
            with opener.open(request, timeout=timeout) as response:
                return int(response.status), _decode(response.read())
        except urllib.error.HTTPError as err:
            return err.code, _decode(err.read())

    return send


def _decode(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")


def _check_host(url: str) -> None:
    """Refuse any URL that is not on one of the two fixed hosts."""

    parsed = urllib.parse.urlsplit(url)
    if f"{parsed.scheme}://{parsed.netloc}" not in ALLOWED_HOSTS:
        raise BrokerError(f"refusing to contact {parsed.scheme}://{parsed.netloc}")


def _num(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | str | Decimal):
        raise BrokerError(f"{name}: not a number ({value!r})")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise BrokerError(f"{name}: not a number ({value!r})") from exc
    if not number.is_finite():
        raise BrokerError(f"{name}: not finite ({value!r})")
    return number


def _zulu(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass
class AlpacaPaperBroker:
    """``Broker`` over Alpaca's paper trading REST API. See the module docstring.

    There is deliberately no host parameter: the trading host is ``TRADING_HOST``.
    ``transport`` exists so tests can use an in-process fake server.
    """

    key_id: str
    secret_key: str
    transport: Transport = field(default_factory=urllib_transport, repr=False)
    feed: str = "iex"  # free market-data feed; "sip" needs a subscription
    clock: Callable[[], datetime] = field(default=system_clock, repr=False)
    account_id: str = field(default="", init=False)

    @classmethod
    def from_env(cls, **kwargs: Any) -> AlpacaPaperBroker:
        """Build from ``APCA_API_KEY_ID`` / ``APCA_API_SECRET_KEY``. Refuses an
        ``APCA_API_BASE_URL`` that points anywhere but the paper host."""

        base = os.environ.get("APCA_API_BASE_URL", "").strip().rstrip("/")
        if base and base != TRADING_HOST:
            raise BrokerError(
                f"APCA_API_BASE_URL is {base!r}; this adapter only trades on {TRADING_HOST}"
            )
        key, secret = os.environ.get("APCA_API_KEY_ID"), os.environ.get("APCA_API_SECRET_KEY")
        if not key or not secret:
            raise BrokerError("set APCA_API_KEY_ID and APCA_API_SECRET_KEY (paper keys)")
        return cls(key, secret, **kwargs)

    def __post_init__(self) -> None:
        if not self.key_id or not self.secret_key:
            raise BrokerError("an Alpaca paper key id and secret are required")
        if self.key_id.startswith(LIVE_KEY_PREFIX):
            raise BrokerError(
                "this looks like a LIVE Alpaca key (id starts with 'AK'); "
                "foundry-exec trades paper accounts only: use a paper key (starts with 'PK')"
            )
        if self.feed not in FEEDS:
            raise BrokerError(f"unknown market data feed {self.feed!r}; use one of {sorted(FEEDS)}")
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

    def _send(self, method: str, url: str, body: bytes | None = None) -> tuple[int, Any]:
        _check_host(url)
        return self.transport(method, url, self._headers(), body)

    def _get(self, url: str) -> Any:
        path = url.split("?")[0]
        try:
            status, data = self._send("GET", url)
        except Exception as exc:
            raise BrokerError(f"GET {path} failed: {type(exc).__name__}: {exc}") from exc
        if status != 200:
            raise BrokerError(f"GET {path} -> HTTP {status}: {str(data)[:200]}")
        return data

    # -- reads ----------------------------------------------------------------------

    def _order_rows(self, query: Mapping[str, object], what: str) -> list[Any]:
        rows = self._get(TRADING_HOST + "/v2/orders?" + urllib.parse.urlencode(query))
        if not isinstance(rows, list):
            raise BrokerError("unexpected /v2/orders response")
        if len(rows) >= ORDER_PAGE_LIMIT:
            raise BrokerError(f"{ORDER_PAGE_LIMIT}+ {what}: refusing a truncated read")
        return rows

    def _orders(self, session: date) -> tuple[BrokerOrder, ...]:
        """``session``'s orders (any status), then every order still open that was
        created before the session ended, merged by order id."""

        start = datetime.combine(session, time(0, 0), ET)
        end = _zulu(start + timedelta(days=1))
        common = {"limit": ORDER_PAGE_LIMIT, "direction": "asc", "nested": "false"}
        today = self._order_rows(
            {**common, "status": "all", "after": _zulu(start - timedelta(seconds=1)), "until": end},
            "orders in one session",
        )
        still_open = self._order_rows({**common, "status": "open", "until": end}, "open orders")
        merged: dict[str, BrokerOrder] = {}
        try:
            for row in [*today, *still_open]:
                order = _order(row)
                merged.setdefault(order.order_id, order)
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise BrokerError(f"unexpected order row: {type(exc).__name__}: {exc}") from exc
        return tuple(merged.values())

    def snapshot(self, session: date) -> BrokerSnapshot:
        """Orders, then account and positions, then orders again. Returned only when
        both order reads agree, so a fill landing mid-read cannot split the picture."""

        for _ in range(SNAPSHOT_ATTEMPTS):
            before = self._orders(session)
            account = self._get(TRADING_HOST + "/v2/account")
            positions = self._get(TRADING_HOST + "/v2/positions")
            after = self._orders(session)
            if _fingerprint(before) != _fingerprint(after):
                continue
            if not isinstance(account, dict) or not isinstance(positions, list):
                raise BrokerError("unexpected /v2/account or /v2/positions response")
            if str(account.get("account_number") or account.get("id")) != self.account_id:
                raise BrokerError("the account behind these keys changed")
            try:
                held = tuple(_position(p) for p in positions)
            except (KeyError, TypeError, AttributeError, ValueError) as exc:
                raise BrokerError(f"unexpected position row: {exc}") from exc
            return BrokerSnapshot(
                account_id=self.account_id,
                session=session,
                observed_at=self.clock(),
                cash=_num(account.get("cash"), "cash"),
                positions=held,
                orders=after,
            )
        raise BrokerError("orders kept changing while reading the account; try again")

    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]:
        """Latest quotes from the data host. A symbol without a well-formed, timestamped
        quote is omitted, never guessed; the gate then withholds its order."""

        wanted = sorted(set(symbols))
        if not wanted:
            return {}
        query = urllib.parse.urlencode({"symbols": ",".join(wanted), "feed": self.feed})
        data = self._get(DATA_HOST + "/v2/stocks/quotes/latest?" + query)
        rows = data.get("quotes") if isinstance(data, dict) else None
        if not isinstance(rows, dict):
            raise BrokerError("unexpected quotes response")
        out: dict[str, Quote] = {}
        for symbol, q in rows.items():
            if symbol not in wanted:
                continue
            try:
                stamp = str(q["t"]).replace("Z", "+00:00")
                as_of = datetime.fromisoformat(_trim_fraction(stamp))
                out[symbol] = Quote(symbol, _num(q["bp"], "bp"), _num(q["ap"], "ap"), as_of)
            except (KeyError, TypeError, ValueError, BrokerError):
                continue  # omit rather than guess; the gate withholds the order
        return out

    # -- writes (once, never retried) -------------------------------------------------

    def place(self, order: PricedOrder) -> SubmitResult:
        intent = order.intent
        body = json.dumps(
            {
                "symbol": intent.symbol,
                "qty": str(intent.quantity),
                "side": "buy" if intent.side is Side.BUY else "sell",
                "type": "limit",
                "time_in_force": "day",
                "limit_price": order.limit_text,
                "client_order_id": intent.intent_id,
            }
        ).encode()
        try:
            status, data = self._send("POST", TRADING_HOST + "/v2/orders", body)
        except Exception as exc:  # no reply: it may have reached the broker
            return SubmitResult(Status.UNCERTAIN, None, f"{type(exc).__name__}: {exc}"[:200])
        if status == 200 and isinstance(data, dict) and data.get("id"):
            if data.get("client_order_id") not in (None, intent.intent_id):
                return SubmitResult(Status.UNCERTAIN, None, "reply client_order_id mismatch")
            return SubmitResult(Status.SUBMITTED, str(data["id"]), str(data.get("status", "")))
        if status in (403, 422):
            message = str(data.get("message", "")) if isinstance(data, dict) else ""
            if "client_order_id" in message:
                # "client_order_id must be unique": an order with this tag already
                # exists, so this is not a refusal with no order behind it.
                return SubmitResult(Status.UNCERTAIN, None, f"HTTP {status}: {message}"[:200])
            return SubmitResult(Status.REJECTED_BY_BROKER, None, f"HTTP {status}: {message}")
        return SubmitResult(Status.UNCERTAIN, None, f"HTTP {status}")

    def cancel(self, order_id: str) -> SubmitResult:
        """``DELETE /v2/orders/{id}`` once. 200/204 accepted; 404/422 refused (no such
        order, or no longer cancelable); anything else uncertain."""

        if not str(order_id).strip():
            return SubmitResult(Status.REJECTED_BY_BROKER, None, "empty order id: nothing sent")
        url = TRADING_HOST + "/v2/orders/" + urllib.parse.quote(str(order_id), safe="")
        try:
            status, data = self._send("DELETE", url)
        except Exception as exc:
            return SubmitResult(Status.UNCERTAIN, order_id, f"{type(exc).__name__}: {exc}"[:200])
        if status in (200, 204):
            return SubmitResult(Status.SUBMITTED, order_id, "cancel requested")
        if status in (404, 422):
            message = data.get("message", "") if isinstance(data, dict) else ""
            return SubmitResult(Status.REJECTED_BY_BROKER, order_id, f"HTTP {status}: {message}")
        return SubmitResult(Status.UNCERTAIN, order_id, f"HTTP {status}")


def _order(row: Mapping[str, Any]) -> BrokerOrder:
    """One ``/v2/orders`` row. Every order is reported, whatever its asset class."""

    side = {"buy": Side.BUY, "sell": Side.SELL}.get(row.get("side"))  # type: ignore[arg-type]
    if side is None:
        raise BrokerError(f"order {row.get('id')}: unknown side {row.get('side')!r}")
    filled = _num(row.get("filled_qty") or 0, "filled_qty")
    # A notional (dollar-amount) order has no share quantity; report what has filled so
    # the order is still seen (and, being unclaimed, halts the engine).
    qty = filled if row.get("qty") is None and row.get("notional") is not None else None
    qty = _num(row.get("qty"), "qty") if qty is None else qty
    avg = row.get("filled_avg_price")
    raw = str(row.get("status"))
    return BrokerOrder(
        order_id=str(row["id"]),
        client_tag=str(row.get("client_order_id") or ""),
        symbol=str(row["symbol"]),
        side=side,
        qty=qty,
        filled_qty=filled,
        avg_fill_price=_num(avg, "filled_avg_price") if avg is not None else None,
        raw_status=raw,
        state=classify_status(raw, qty, filled, STATUS_MAP),
    )


def _position(row: Mapping[str, Any]) -> Position:
    """One ``/v2/positions`` row. Short positions are negative whichever sign Alpaca
    puts on ``qty``: ``side`` decides."""

    size = abs(_num(row["qty"], "qty"))
    side = row.get("side")
    if side not in (None, "long", "short"):
        raise BrokerError(f"position {row.get('symbol')}: unknown side {side!r}")
    signed = (
        -size if side == "short" or (side is None and str(row["qty"]).startswith("-")) else size
    )
    return Position(str(row["symbol"]), signed, _num(row.get("current_price") or 0, "price"))


def _fingerprint(orders: tuple[BrokerOrder, ...]) -> tuple[tuple[str, str, Decimal], ...]:
    return tuple(sorted((o.order_id, o.raw_status, o.filled_qty) for o in orders))


def _trim_fraction(stamp: str) -> str:
    """Alpaca sends nanoseconds; ``fromisoformat`` accepts at most microseconds."""

    if "." not in stamp:
        return stamp
    head, _, rest = stamp.partition(".")
    digits = "".join(ch for ch in rest if ch.isdigit())
    zone = rest[len(digits) :]
    return f"{head}.{digits[:6].ljust(6, '0')}{zone}"


__all__ = [
    "ALLOWED_HOSTS",
    "DATA_HOST",
    "LIVE_KEY_PREFIX",
    "STATUS_MAP",
    "TRADING_HOST",
    "AlpacaPaperBroker",
    "Transport",
    "urllib_transport",
]

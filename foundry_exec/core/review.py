"""Optional reviewers: where an LLM, a human or a rule can sit. They can only remove risk.

Two stages, both plain callables taking a typed, read-only context:

``Judge = Callable[[JudgeContext], JudgeDecision]``
    Runs before orders are sized. May veto names (they keep their current position),
    choose a gross scale of 1.0, 0.5 or 0.0, or pause the session.
``Auditor = Callable[[AuditContext], AuditDecision]``
    Runs after sizing. Per order: approve, shrink to a strictly smaller positive whole
    quantity, or reject.

The engine and gate enforce the rules, not the reviewer:

* a veto for a name that is not in the strategy's targets is ignored (no added names);
* a shrink that is not a strictly smaller positive int rejects that order;
* verdicts for unknown intent ids are ignored; an intent with no verdict is rejected;
* a reviewer gets frozen copies and read-only views, never the broker, store or gate.

Failures fall back conservatively: an exception, timeout, wrong return type or malformed
value makes the judge PAUSE (no orders) and the auditor REJECT every order it was shown.
For the judge, malformed includes a ``reason`` that is not text and vetoes that are not
a collection of well-formed symbols (a bare string such as ``"BBB"`` is refused, never
read as the letters ``B``).

Input is capped (incident 2026-11-23, where a reviewer lost an 88-symbol scope list to
context compaction): at most ``MAX_REVIEW_ITEMS`` names or orders per call. The cap can
be lowered per engine, never raised (``review_cap``). Larger
inputs are split into deterministic chunks; each chunk carries its own full scope list.
A judge chunk's positions and prices cover only its own names (holdings elsewhere are a
count, ``held_outside_scope``), so its size is bounded by the cap, not by the book.
A chunk whose answer misses any id in its scope falls back for that chunk. Chunk results
merge most-restrictively: any pause pauses, the smallest gross scale wins, vetoes unite.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, TypeVar

from foundry_exec.core.strategy import SYMBOL
from foundry_exec.core.types import Intent

MAX_REVIEW_ITEMS = 40
GROSS_SCALES: tuple[float, ...] = (1.0, 0.5, 0.0)

T = TypeVar("T")


class AuditAction(StrEnum):
    APPROVE = "approve"
    SHRINK = "shrink"
    REJECT = "reject"


@dataclass(frozen=True, slots=True)
class JudgeDecision:
    vetoes: frozenset[str] = frozenset()
    gross_scale: float = 1.0
    pause: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.vetoes, str | bytes):
            # frozenset("BBB") would be {"B"}: the intended veto silently lost.
            raise TypeError("vetoes must be a collection of symbols, not one string")
        object.__setattr__(self, "vetoes", frozenset(self.vetoes))


#: What every judge failure becomes.
PAUSE = JudgeDecision(gross_scale=0.0, pause=True, reason="reviewer fallback: pause")
APPROVE = JudgeDecision()


@dataclass(frozen=True, slots=True)
class OrderVerdict:
    action: AuditAction
    qty: int | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class AuditDecision:
    per_order: Mapping[str, OrderVerdict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "per_order", MappingProxyType(dict(self.per_order)))


def _ro(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True, slots=True)
class JudgeContext:
    """One judge call: a chunk of the strategy's targets, read-only.

    ``positions`` and ``prices`` cover only the names in ``scope``, so a call's size is
    bounded by the review cap whatever the size of the book. ``held_outside_scope``
    counts the other names held.
    """

    session: date
    now: datetime
    book_value: float
    targets: Mapping[str, float]  # only this chunk's names
    positions: Mapping[str, int]  # only this chunk's names
    prices: Mapping[str, float]  # only this chunk's names
    scope: tuple[str, ...]  # every name this call must consider (== sorted targets)
    chunk: int = 1
    chunks: int = 1
    held_outside_scope: int = 0

    def __post_init__(self) -> None:
        for name in ("targets", "positions", "prices"):
            object.__setattr__(self, name, _ro(getattr(self, name)))
        object.__setattr__(self, "scope", tuple(self.scope))


@dataclass(frozen=True, slots=True)
class AuditContext:
    """One auditor call: a chunk of sized orders, read-only."""

    session: date
    now: datetime
    book_value: float
    orders: tuple[Intent, ...]
    positions: Mapping[str, int]  # only this chunk's symbols
    prices: Mapping[str, float]  # only this chunk's symbols
    scope: tuple[str, ...]  # every intent id this call must answer for
    chunk: int = 1
    chunks: int = 1
    held_outside_scope: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "orders", tuple(self.orders))
        for name in ("positions", "prices"):
            object.__setattr__(self, name, _ro(getattr(self, name)))
        object.__setattr__(self, "scope", tuple(self.scope))


Judge = Callable[[JudgeContext], JudgeDecision]
Auditor = Callable[[AuditContext], AuditDecision]


@dataclass(frozen=True, slots=True)
class JudgeResult:
    decision: JudgeDecision
    fallbacks: tuple[str, ...] = ()  # one line per chunk that fell back
    calls: int = 0


@dataclass(frozen=True, slots=True)
class AuditResult:
    verdicts: Mapping[str, OrderVerdict]
    fallbacks: tuple[str, ...] = ()
    calls: int = 0


# ------------------------------------------------------------------------- helpers


def review_cap(max_items: int) -> int:
    """Validate a per-call review cap. It may be lowered, never raised above
    ``MAX_REVIEW_ITEMS``: a larger cap would bring back the 88-name calls that lost their
    scope on 2026-11-23. Raises ``ValueError`` otherwise."""

    if isinstance(max_items, bool) or not isinstance(max_items, int):
        raise ValueError("max_items must be an int")
    if not 1 <= max_items <= MAX_REVIEW_ITEMS:
        raise ValueError(f"max_items must be within [1, {MAX_REVIEW_ITEMS}], got {max_items}")
    return max_items


def chunked(items: Sequence[T], size: int = MAX_REVIEW_ITEMS) -> list[tuple[T, ...]]:
    """Split ``items`` into consecutive chunks of at most ``size``. Never empty."""

    if size < 1:
        raise ValueError("chunk size must be at least 1")
    if not items:
        return [()]
    return [tuple(items[i : i + size]) for i in range(0, len(items), size)]


def call_with_timeout(fn: Callable[[T], object], arg: T, timeout: float | None) -> object:
    """Call ``fn(arg)``; raise ``TimeoutError`` if it takes longer than ``timeout``.

    The call runs on a daemon thread when a timeout is set, so a hung reviewer cannot
    hold the session (or the interpreter) open; its late answer is discarded.
    """

    if timeout is None:
        return fn(arg)
    box: dict[str, object] = {}

    def target() -> None:
        try:
            box["value"] = fn(arg)
        except BaseException as exc:
            box["error"] = exc

    worker = threading.Thread(target=target, name="foundry-exec-reviewer", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError(f"reviewer did not answer within {timeout}s")
    if "error" in box:
        error = box["error"]
        assert isinstance(error, BaseException)
        raise error
    return box.get("value")


def _valid_judgement(value: object) -> JudgeDecision:
    if not isinstance(value, JudgeDecision):
        raise TypeError(f"judge returned {type(value).__name__}, not JudgeDecision")
    if not isinstance(value.pause, bool):
        raise TypeError("pause must be a bool")
    scale = value.gross_scale
    if isinstance(scale, bool) or not isinstance(scale, int | float) or scale not in GROSS_SCALES:
        raise ValueError(f"gross_scale must be one of {GROSS_SCALES}, got {scale!r}")
    if not isinstance(value.vetoes, frozenset):
        raise TypeError("vetoes must be a set of symbols")
    if not all(isinstance(v, str) and SYMBOL.match(v) for v in value.vetoes):
        raise TypeError("vetoes must be well-formed symbols")
    if not isinstance(value.reason, str):
        raise TypeError(f"reason must be text, got {type(value.reason).__name__}")
    return value


# --------------------------------------------------------------------------- judge


def run_judge(
    judge: Judge | None,
    *,
    session: date,
    now: datetime,
    book_value: float,
    targets: Mapping[str, float],
    positions: Mapping[str, int],
    prices: Mapping[str, float],
    timeout: float | None = None,
    max_items: int = MAX_REVIEW_ITEMS,
) -> JudgeResult:
    """Run ``judge`` over chunks of ``targets`` and merge most-restrictively.

    With no judge, everything is approved at full scale. Vetoes for names outside a
    chunk's scope are dropped, so a judge can never add a name.
    """

    review_cap(max_items)
    if judge is None:
        return JudgeResult(APPROVE)
    names = sorted(targets)
    chunks = chunked(names, max_items)
    vetoes: set[str] = set()
    scale = 1.0
    pause = False
    reasons: list[str] = []
    fallbacks: list[str] = []
    held = {s for s, q in positions.items() if q}
    for index, scope in enumerate(chunks, start=1):
        in_scope = set(scope)
        ctx = JudgeContext(
            session=session,
            now=now,
            book_value=book_value,
            targets={s: targets[s] for s in scope},
            positions={s: positions[s] for s in scope if s in positions},
            prices={s: prices[s] for s in scope if s in prices},
            scope=scope,
            chunk=index,
            chunks=len(chunks),
            held_outside_scope=len(held - in_scope),
        )
        try:
            decision = _valid_judgement(call_with_timeout(judge, ctx, timeout))
        except Exception as exc:
            fallbacks.append(f"judge chunk {index}/{len(chunks)}: {type(exc).__name__}: {exc}")
            decision = PAUSE
        vetoes |= set(decision.vetoes) & set(scope)
        scale = min(scale, float(decision.gross_scale))
        pause = pause or decision.pause
        if decision.reason:
            reasons.append(decision.reason)
    merged = JudgeDecision(
        vetoes=frozenset(vetoes),
        gross_scale=0.0 if pause else scale,
        pause=pause,
        reason="; ".join(reasons)[:500],
    )
    return JudgeResult(merged, tuple(fallbacks), len(chunks))


# --------------------------------------------------------------------------- audit


def run_audit(
    auditor: Auditor | None,
    intents: Sequence[Intent],
    *,
    session: date,
    now: datetime,
    book_value: float,
    positions: Mapping[str, int],
    prices: Mapping[str, float],
    timeout: float | None = None,
    max_items: int = MAX_REVIEW_ITEMS,
) -> AuditResult:
    """Run ``auditor`` over chunks of ``intents``; returns one verdict per intent.

    With no auditor every order is approved as sized. A chunk whose call fails, returns
    the wrong type, or misses any intent id in its scope is rejected as a whole.
    Verdicts for ids outside a chunk's scope are ignored. Whether each remaining verdict
    is acceptable (e.g. a shrink that is really smaller) is enforced by the gate.
    """

    review_cap(max_items)
    ordered = sorted(intents, key=lambda i: i.intent_id)
    if auditor is None:
        approve = OrderVerdict(AuditAction.APPROVE)
        return AuditResult(MappingProxyType({i.intent_id: approve for i in ordered}))
    if not ordered:
        return AuditResult(MappingProxyType({}))
    chunks = chunked(ordered, max_items)
    verdicts: dict[str, OrderVerdict] = {}
    fallbacks: list[str] = []
    held = {s for s, q in positions.items() if q}
    for index, chunk in enumerate(chunks, start=1):
        scope = tuple(i.intent_id for i in chunk)
        in_scope = {i.symbol for i in chunk}
        ctx = AuditContext(
            session=session,
            now=now,
            book_value=book_value,
            orders=chunk,
            positions={s: positions[s] for s in in_scope if s in positions},
            prices={s: prices[s] for s in in_scope if s in prices},
            scope=scope,
            chunk=index,
            chunks=len(chunks),
            held_outside_scope=len(held - in_scope),
        )
        try:
            decision = call_with_timeout(auditor, ctx, timeout)
            if not isinstance(decision, AuditDecision):
                raise TypeError(f"auditor returned {type(decision).__name__}")
            missing = [iid for iid in scope if iid not in decision.per_order]
            if missing:
                raise ValueError(f"no verdict for {len(missing)} of {len(scope)} orders")
            malformed = 0
            for iid in scope:
                verdict = decision.per_order[iid]
                if not isinstance(verdict, OrderVerdict):
                    verdict = OrderVerdict(AuditAction.REJECT, None, "malformed verdict")
                    malformed += 1
                verdicts[iid] = verdict
            if malformed:  # rejected either way; say so, so the fallback is never silent
                fallbacks.append(
                    f"audit chunk {index}/{len(chunks)}: {malformed} malformed verdict(s) rejected"
                )
        except Exception as exc:
            fallbacks.append(f"audit chunk {index}/{len(chunks)}: {type(exc).__name__}: {exc}")
            for iid in scope:
                verdicts[iid] = OrderVerdict(AuditAction.REJECT, None, "reviewer fallback")
    return AuditResult(MappingProxyType(verdicts), tuple(fallbacks), len(chunks))


# ---------------------------------------------------- JSON helpers for model reviewers


def judge_payload(ctx: JudgeContext) -> dict[str, Any]:
    """A JSON-serialisable view of a judge call, for prompting a model."""

    return {
        "session": ctx.session.isoformat(),
        "book_value": round(ctx.book_value, 2),
        "chunk": [ctx.chunk, ctx.chunks],
        "scope": list(ctx.scope),
        "targets": {s: ctx.targets[s] for s in ctx.scope},
        "current_weights": {
            s: round(q * ctx.prices.get(s, 0.0) / ctx.book_value, 6) if ctx.book_value else 0.0
            for s, q in sorted(ctx.positions.items())
            if s in ctx.scope
        },
        "other_holdings": ctx.held_outside_scope,
    }


def audit_payload(ctx: AuditContext) -> dict[str, Any]:
    """A JSON-serialisable view of an audit call, for prompting a model."""

    return {
        "session": ctx.session.isoformat(),
        "book_value": round(ctx.book_value, 2),
        "chunk": [ctx.chunk, ctx.chunks],
        "scope": list(ctx.scope),
        "orders": [
            {
                "intent_id": i.intent_id,
                "symbol": i.symbol,
                "side": i.side.value,
                "quantity": i.quantity,
                "reference_price": format(i.reference_price, "f"),
            }
            for i in ctx.orders
        ],
    }


def _json_object(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise ValueError("expected text")
    body = text.strip()
    if body.startswith("```"):
        body = body.strip("`").strip()
        body = body.removeprefix("json").strip()
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def parse_judge_json(text: str) -> JudgeDecision:
    """Strictly parse ``{"vetoes": [...], "gross_scale": 1.0|0.5|0.0, "pause": bool}``
    (``reason`` optional). Raises ``ValueError`` on anything else."""

    data = _json_object(text)
    extra = set(data) - {"vetoes", "gross_scale", "pause", "reason"}
    if extra or not {"vetoes", "gross_scale", "pause"} <= set(data):
        raise ValueError("judge JSON must have exactly vetoes, gross_scale, pause (+reason)")
    vetoes, scale, pause = data["vetoes"], data["gross_scale"], data["pause"]
    if not isinstance(vetoes, list) or not all(isinstance(v, str) for v in vetoes):
        raise ValueError("vetoes must be a list of symbols")
    if isinstance(scale, bool) or not isinstance(scale, int | float) or scale not in GROSS_SCALES:
        raise ValueError("gross_scale must be 1.0, 0.5 or 0.0")
    if not isinstance(pause, bool):
        raise ValueError("pause must be true or false")
    reason = data.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError("reason must be text")
    return JudgeDecision(frozenset(vetoes), float(scale), pause, reason)


def parse_audit_json(text: str) -> AuditDecision:
    """Strictly parse ``{"<intent id>": {"action": "approve"|"reject"|"shrink",
    "qty": int (shrink only), "reason": str (optional)}}``. Raises ``ValueError``."""

    data = _json_object(text)
    out: dict[str, OrderVerdict] = {}
    for iid, raw in data.items():
        if not isinstance(raw, dict):
            raise ValueError(f"{iid}: verdict must be an object")
        if set(raw) - {"action", "qty", "reason"}:
            raise ValueError(f"{iid}: unexpected keys")
        action = AuditAction(str(raw.get("action")))
        qty = raw.get("qty")
        if action is AuditAction.SHRINK:
            if type(qty) is not int:
                raise ValueError(f"{iid}: shrink needs an integer qty")
        elif qty is not None:
            raise ValueError(f"{iid}: only shrink carries a qty")
        reason = raw.get("reason", "")
        if not isinstance(reason, str):
            raise ValueError(f"{iid}: reason must be text")
        out[str(iid)] = OrderVerdict(action, qty, reason)
    return AuditDecision(out)


__all__ = [
    "APPROVE",
    "GROSS_SCALES",
    "MAX_REVIEW_ITEMS",
    "PAUSE",
    "AuditAction",
    "AuditContext",
    "AuditDecision",
    "AuditResult",
    "Auditor",
    "Judge",
    "JudgeContext",
    "JudgeDecision",
    "JudgeResult",
    "OrderVerdict",
    "audit_payload",
    "call_with_timeout",
    "chunked",
    "judge_payload",
    "parse_audit_json",
    "parse_judge_json",
    "review_cap",
    "run_audit",
    "run_judge",
]

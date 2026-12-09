"""Optional reviewers: where an LLM (or a human, or a rule) can sit.

A reviewer gets two chances to intervene, and both can only *remove* risk:

``judge``
    Before orders are sized: veto names (they keep their current position) and choose a
    gross scale of 1.0, 0.5 or 0.0, or pause. Any other scale pauses the session.
``audit``
    After orders are sized: approve, shrink (to a strictly smaller positive quantity) or
    reject each order. A missing or malformed verdict rejects that order.

The gate enforces these rules, so a reviewer that misbehaves can only make the book
smaller. ``JsonReviewer`` wraps any text-in, text-out model call.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from foundry_exec.core.gate import Intent, Judgment, Verdict

from foundry_exec.strategy import StrategyContext


class Reviewer(Protocol):
    def judge(self, ctx: StrategyContext, targets: Mapping[str, float]) -> Judgment: ...

    def audit(self, ctx: StrategyContext, intents: Sequence[Intent]) -> Mapping[str, Verdict]: ...


class ApproveAll:
    """The default: no reviewer. Code decides alone."""

    def judge(self, ctx: StrategyContext, targets: Mapping[str, float]) -> Judgment:
        return Judgment()

    def audit(self, ctx: StrategyContext, intents: Sequence[Intent]) -> Mapping[str, Verdict]:
        return {i.intent_id: Verdict("approve") for i in intents}


PAUSE = Judgment(pause=True)

JUDGE_PROMPT = """You review a trading strategy's target portfolio before orders are sized.
You may only reduce risk. Reply with JSON only, exactly:
{{"vetoes": [<symbols to leave untouched today>], "gross_scale": 1.0 | 0.5 | 0.0, "pause": false}}

Session: {session}
Book value: {book_value:.2f}
Targets (weight of book): {targets}
Current weights: {current}
"""

AUDIT_PROMPT = """You audit orders a deterministic engine has sized. You may only reduce risk.
For every order id reply with "approve", "reject", or "shrink" with a smaller positive
integer quantity. Reply with JSON only, exactly:
{{"<order id>": {{"verdict": "approve"}}, "<order id>": {{"verdict": "shrink", "shrink_qty": 10}}}}

Orders:
{orders}
"""


@dataclass
class JsonReviewer:
    """Ask any model for JSON judgments. Malformed output fails closed.

    ``call`` takes a prompt and returns the model's raw text, e.g.
    ``lambda p: client.messages.create(..., messages=[{"role": "user", "content": p}])
    .content[0].text``. Unparseable judgments pause the session; unparseable audits
    reject every order.
    """

    call: Callable[[str], str]

    def judge(self, ctx: StrategyContext, targets: Mapping[str, float]) -> Judgment:
        prompt = JUDGE_PROMPT.format(
            session=ctx.session.isoformat(),
            book_value=ctx.book_value,
            targets=json.dumps(dict(sorted(targets.items()))),
            current=json.dumps({s: round(ctx.weight(s), 4) for s in sorted(ctx.positions)}),
        )
        try:
            data = _json_object(self.call(prompt))
            vetoes = data.get("vetoes", [])
            scale = data.get("gross_scale", 1.0)
            pause = data.get("pause", False)
            if not isinstance(vetoes, list) or not all(isinstance(v, str) for v in vetoes):
                return PAUSE
            if isinstance(scale, bool) or not isinstance(scale, int | float):
                return PAUSE
            if not isinstance(pause, bool):
                return PAUSE
            # The gate also treats a scale outside 1.0 / 0.5 / 0.0 as a pause.
            return Judgment(vetoes=frozenset(vetoes), gross_scale=float(scale), pause=pause)
        except Exception:
            return PAUSE

    def audit(self, ctx: StrategyContext, intents: Sequence[Intent]) -> Mapping[str, Verdict]:
        if not intents:
            return {}
        orders = "\n".join(
            f"- {i.intent_id}: {i.side.value} {i.quantity} {i.symbol} @ ~{i.reference_price:.2f}"
            for i in intents
        )
        try:
            data = _json_object(self.call(AUDIT_PROMPT.format(orders=orders)))
        except Exception:
            return {}  # every order is rejected as audit_missing
        verdicts: dict[str, Verdict] = {}
        for intent in intents:
            raw = data.get(intent.intent_id)
            if isinstance(raw, Mapping) and isinstance(raw.get("verdict"), str):
                qty = raw.get("shrink_qty")
                verdicts[intent.intent_id] = Verdict(
                    raw["verdict"], qty if type(qty) is int else None
                )
        return verdicts


def _json_object(text: str) -> dict[str, object]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


__all__ = ["ApproveAll", "JsonReviewer", "Reviewer"]

"""A model reviewer over any OpenAI-compatible chat-completions API.

Needs ``pip install 'foundry-exec[openai]'`` unless you pass your own ``client``.

    from foundry_exec.reviewers.openai_compat import openai_reviewers

    judge, auditor = openai_reviewers(model="gpt-4.1-mini")            # OPENAI_API_KEY
    judge, auditor = openai_reviewers(model="llama3.1", base_url="http://localhost:11434/v1",
                                      api_key="unused")                # any compatible server
    engine = Engine(strategy, broker, claims, state, judge=judge, auditor=auditor,
                    review_timeout=60)

The model only ever sees a JSON view of one review chunk (``judge_payload`` /
``audit_payload``) and answers in JSON. Parsing is strict: anything other than exactly
the documented shape raises, and so does a truncated, empty or oversized exchange. The
engine turns any exception into its conservative fallback (the judge pauses the session;
the auditor rejects every order in the chunk), so a confused model can only make the
book smaller, never larger. The reviewer has no access to the broker, the claim store or
the gate; the gate also re-checks every verdict (no added names, no larger orders).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from foundry_exec._extras import require
from foundry_exec.core.review import (
    AuditContext,
    AuditDecision,
    Auditor,
    Judge,
    JudgeContext,
    JudgeDecision,
    audit_payload,
    judge_payload,
    parse_audit_json,
    parse_judge_json,
)

#: Payloads above this many characters are refused rather than truncated (incident
#: 2026-11-23: a reviewer lost part of its scope when its context was compacted).
MAX_INPUT_CHARS = 40_000

JUDGE_INSTRUCTIONS = """\
You review a trading strategy's target portfolio before orders are sized. You can only
remove risk. Input: JSON with "scope" (every symbol you must consider), "targets"
(symbol -> target weight of book value) and "current_weights".
Answer with ONE JSON object and nothing else:
{"vetoes": [symbols from scope to leave unchanged], "gross_scale": 1.0 | 0.5 | 0.0,
 "pause": true | false, "reason": "one short sentence"}
Use gross_scale 0.5 or 0.0 to shrink the whole book, pause to stop trading today.
"""

AUDIT_INSTRUCTIONS = """\
You audit sized orders before they are sent. You can only remove risk. Input: JSON with
"scope" (every intent_id you must answer for) and "orders".
Answer with ONE JSON object and nothing else, with exactly one key per intent_id in scope:
{"<intent_id>": {"action": "approve" | "reject" | "shrink", "qty": <int, shrink only,
 strictly smaller than the order's quantity>, "reason": "short text"}}
"""


class ReviewerError(ValueError):
    """The model's reply was missing, truncated, oversized or not the required JSON."""


def _get(obj: Any, name: str) -> Any:
    """Attribute or mapping access, so SDK objects and plain dicts both work."""

    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


@dataclass
class OpenAICompatReviewer:
    """Judge and auditor backed by one chat-completions model.

    ``client`` is anything with ``client.chat.completions.create(**kwargs)`` returning an
    OpenAI-shaped response. When omitted, an ``openai.OpenAI`` client is created on first
    use (the ``openai`` package is imported only then).
    """

    model: str
    client: Any = None
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    timeout: float = 60.0
    temperature: float = 0.0
    max_output_tokens: int = 4_000
    json_mode: bool = True
    max_input_chars: int = MAX_INPUT_CHARS
    judge_instructions: str = JUDGE_INSTRUCTIONS
    audit_instructions: str = AUDIT_INSTRUCTIONS

    def __post_init__(self) -> None:
        if not self.model:
            raise ValueError("model is required")
        if isinstance(self.max_input_chars, bool) or not isinstance(self.max_input_chars, int):
            raise ValueError("max_input_chars must be an int")
        if not 1 <= self.max_input_chars <= MAX_INPUT_CHARS:
            # It may be lowered, never raised: the cap is what keeps a call's scope
            # from being lost (incident 2026-11-23).
            raise ValueError(f"max_input_chars must be within [1, {MAX_INPUT_CHARS}]")
        if self.timeout <= 0:
            raise ValueError("timeout must be positive")

    # -- transport -----------------------------------------------------------------

    def _chat(self) -> Any:
        if self.client is None:
            openai = require("openai", "openai")
            self.client = openai.OpenAI(
                base_url=self.base_url, api_key=self.api_key, timeout=self.timeout
            )
        return self.client

    def complete(self, instructions: str, payload: Mapping[str, Any]) -> str:
        """Send one review request; return the reply text. Raises on anything odd."""

        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if len(body) > self.max_input_chars:
            raise ReviewerError(
                f"review input is {len(body)} characters, over the {self.max_input_chars} cap"
            )
        request: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": body},
            ],
            "temperature": self.temperature,
            "max_tokens": self.max_output_tokens,
        }
        if self.json_mode:
            request["response_format"] = {"type": "json_object"}
        response = self._chat().chat.completions.create(**request)
        choices = _get(response, "choices")
        if not isinstance(choices, list | tuple) or not choices:
            raise ReviewerError("reply has no choices")
        choice = choices[0]
        finish = _get(choice, "finish_reason")
        if finish not in (None, "stop"):
            raise ReviewerError(f"reply did not finish normally (finish_reason={finish!r})")
        content = _get(_get(choice, "message"), "content")
        if not isinstance(content, str) or not content.strip():
            raise ReviewerError("reply has no text content")
        return content

    # -- the two stages --------------------------------------------------------------

    def judge(self, ctx: JudgeContext) -> JudgeDecision:
        """``Judge``: strict JSON in, ``JudgeDecision`` out. Raises on any problem."""

        return parse_judge_json(self.complete(self.judge_instructions, judge_payload(ctx)))

    def audit(self, ctx: AuditContext) -> AuditDecision:
        """``Auditor``: one verdict per intent id in scope, exactly. Raises otherwise."""

        decision = parse_audit_json(self.complete(self.audit_instructions, audit_payload(ctx)))
        answered, scope = set(decision.per_order), set(ctx.scope)
        if answered != scope:
            missing, extra = sorted(scope - answered), sorted(answered - scope)
            raise ReviewerError(
                f"audit must answer exactly its scope: missing {len(missing)}, unknown {len(extra)}"
            )
        return decision


def openai_reviewers(model: str, **options: Any) -> tuple[Judge, Auditor]:
    """``(judge, auditor)`` callables for ``Engine``. ``options`` as for
    ``OpenAICompatReviewer`` (``client``, ``base_url``, ``api_key``, ``timeout``, ...)."""

    reviewer = OpenAICompatReviewer(model, **options)
    return reviewer.judge, reviewer.audit


__all__ = [
    "AUDIT_INSTRUCTIONS",
    "JUDGE_INSTRUCTIONS",
    "MAX_INPUT_CHARS",
    "OpenAICompatReviewer",
    "ReviewerError",
    "openai_reviewers",
]

"""The OpenAI-compatible reviewer, against a fake client. No network, no openai package."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from foundry_exec._extras import MissingExtraError
from foundry_exec.core.review import AuditAction, AuditContext, JudgeContext
from foundry_exec.core.types import Intent, Side
from foundry_exec.reviewers.openai_compat import (
    MAX_INPUT_CHARS,
    OpenAICompatReviewer,
    ReviewerError,
    openai_reviewers,
)
from tests.core.helpers import MON, at, make

NOW: datetime = at(MON)


class FakeClient:
    """Mimics ``client.chat.completions.create`` and records every request."""

    def __init__(self, *replies: object, finish_reason: str = "stop") -> None:
        self.replies = list(replies)
        self.finish_reason = finish_reason
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        text = reply if isinstance(reply, str) else json.dumps(reply)
        message = SimpleNamespace(content=text)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason=self.finish_reason)]
        )


def judge_ctx(*symbols: str) -> JudgeContext:
    names = symbols or ("AAA", "BBB")
    return JudgeContext(
        session=MON,
        now=NOW,
        book_value=100_000.0,
        targets={s: 0.04 for s in names},
        positions={},
        prices={s: 50.0 for s in names},
        scope=tuple(sorted(names)),
    )


def intent(iid: str, qty: int = 10) -> Intent:
    return Intent(iid, MON, "AAA", Side.BUY, qty, Decimal("50"))


def audit_ctx(*ids: str) -> AuditContext:
    orders = tuple(intent(i) for i in ids)
    return AuditContext(
        session=MON,
        now=NOW,
        book_value=100_000.0,
        orders=orders,
        positions={},
        prices={"AAA": 50.0},
        scope=tuple(ids),
    )


def test_judge_parses_strict_json_and_sends_only_the_payload() -> None:
    client = FakeClient({"vetoes": ["BBB"], "gross_scale": 0.5, "pause": False, "reason": "x"})
    judge, _ = openai_reviewers("some-model", client=client)
    decision = judge(judge_ctx())
    assert decision.vetoes == frozenset({"BBB"}) and decision.gross_scale == 0.5
    request = client.requests[0]
    assert request["model"] == "some-model" and request["temperature"] == 0.0
    assert request["response_format"] == {"type": "json_object"}
    payload = json.loads(request["messages"][1]["content"])
    assert payload["scope"] == ["AAA", "BBB"] and set(payload) >= {"targets", "session"}


def test_audit_must_answer_exactly_its_scope() -> None:
    ok = {"i1": {"action": "approve"}, "i2": {"action": "shrink", "qty": 4}}
    reviewer = OpenAICompatReviewer("m", client=FakeClient(ok))
    decision = reviewer.audit(audit_ctx("i1", "i2"))
    assert decision.per_order["i2"].action is AuditAction.SHRINK
    assert decision.per_order["i2"].qty == 4

    missing = OpenAICompatReviewer("m", client=FakeClient({"i1": {"action": "approve"}}))
    with pytest.raises(ReviewerError, match="missing 1"):
        missing.audit(audit_ctx("i1", "i2"))
    extra = OpenAICompatReviewer("m", client=FakeClient({**ok, "i9": {"action": "approve"}}))
    with pytest.raises(ReviewerError, match="unknown 1"):
        extra.audit(audit_ctx("i1", "i2"))


@pytest.mark.parametrize(
    "reply",
    [
        "not json",
        "[]",
        {"vetoes": [], "gross_scale": 0.7, "pause": False},
        {"vetoes": [], "gross_scale": 1.0, "pause": "no"},
        {"vetoes": [], "gross_scale": 1.0, "pause": False, "extra": 1},
        "",
        TimeoutError("server slow"),
    ],
)
def test_bad_judge_replies_raise(reply: object) -> None:
    reviewer = OpenAICompatReviewer("m", client=FakeClient(reply))
    with pytest.raises((ValueError, TimeoutError)):
        reviewer.judge(judge_ctx())


def test_truncated_or_empty_replies_raise() -> None:
    good = {"vetoes": [], "gross_scale": 1.0, "pause": False}
    truncated = OpenAICompatReviewer("m", client=FakeClient(good, finish_reason="length"))
    with pytest.raises(ReviewerError, match="finish_reason"):
        truncated.judge(judge_ctx())
    client = FakeClient(good)
    client.chat.completions.create = lambda **_: SimpleNamespace(choices=[])
    with pytest.raises(ReviewerError, match="no choices"):
        OpenAICompatReviewer("m", client=client).judge(judge_ctx())


def test_oversized_input_is_refused_not_truncated() -> None:
    client = FakeClient()
    reviewer = OpenAICompatReviewer("m", client=client, max_input_chars=200)
    with pytest.raises(ReviewerError, match="over the 200 cap"):
        reviewer.judge(judge_ctx(*(f"S{i:03d}" for i in range(30))))
    assert client.requests == []  # nothing was sent


@pytest.mark.parametrize("cap", [MAX_INPUT_CHARS + 1, 10**9, 0, -5, True])
def test_input_cap_can_be_lowered_never_raised(cap: int) -> None:
    with pytest.raises(ValueError, match="max_input_chars"):
        OpenAICompatReviewer("m", client=FakeClient(), max_input_chars=cap)
    assert (
        OpenAICompatReviewer("m", client=FakeClient(), max_input_chars=500).max_input_chars == 500
    )


def test_dict_shaped_responses_are_accepted() -> None:
    reply = {"vetoes": [], "gross_scale": 1.0, "pause": True}
    client = FakeClient()
    client.chat.completions.create = lambda **_: {
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(reply)}}]
    }
    assert OpenAICompatReviewer("m", client=client, json_mode=False).judge(judge_ctx()).pause


def test_without_a_client_the_openai_extra_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "openai", None)
    reviewer = OpenAICompatReviewer("m")
    with pytest.raises(MissingExtraError, match=r"foundry-exec\[openai\]"):
        reviewer.judge(judge_ctx())


def test_engine_falls_back_conservatively_when_the_model_misbehaves(tmp_path: Path) -> None:
    judge, auditor = openai_reviewers("m", client=FakeClient("I think you should buy more"))
    engine, broker, _ = make(tmp_path, judge=judge, auditor=auditor)
    report = engine.run_session()
    assert report.status == "no_orders" and broker.orders == []
    assert any("judge chunk 1/1" in note for note in report.review)

    approve_all = {"vetoes": [], "gross_scale": 1.0, "pause": False}
    judge, auditor = openai_reviewers("m", client=FakeClient(approve_all, "{}"))
    engine, broker, _ = make(tmp_path / "second", judge=judge, auditor=auditor)
    report = engine.run_session()
    assert broker.orders == []  # the auditor answered for no order: all rejected
    assert any("audit chunk 1/1" in note for note in report.review)

"""The order gate, ported from PR #1's tests to the new types."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from foundry_exec.core.claims import SQLiteClaimStore
from foundry_exec.core.gate import OrderGate, Pricing, RiskLimits, intent_id
from foundry_exec.core.review import AuditAction, JudgeDecision, OrderVerdict
from foundry_exec.core.types import Intent, PricedOrder, Quote, Side, SubmitResult, SubmitStatus

DAY = date(2026, 11, 24)
NOW = datetime(2026, 11, 24, 14, 35, tzinfo=UTC)
PRICES = {"AAA": Decimal(50), "BBB": Decimal(100)}
BOOK = Decimal(100_000)
UNIVERSE = frozenset({"AAA", "BBB"})


def gate(tmp_path: Path, **limits: object) -> OrderGate:
    return OrderGate(
        RiskLimits(**limits),  # type: ignore[arg-type]
        SQLiteClaimStore(tmp_path / "claims.sqlite"),
        "paper-001",
        clock=lambda: NOW,
    )


def intent(symbol: str = "AAA", qty: int = 80, side: Side = Side.BUY) -> Intent:
    return Intent(intent_id(DAY, "s", symbol, side, qty), DAY, symbol, side, qty, PRICES[symbol])


def plan(g: OrderGate, judgment: JudgeDecision, **kw: object) -> list[tuple[str, int]]:
    args: dict[str, object] = {
        "session": DAY,
        "targets": {"AAA": 0.04, "BBB": 0.04},
        "positions": {},
        "prices": PRICES,
        "book_value": BOOK,
        "judgment": judgment,
        "tradable": UNIVERSE,
    }
    args.update(kw)
    return sorted((i.symbol, i.quantity) for i in g.plan(**args).intents)  # type: ignore[arg-type]


def test_position_limit_can_never_exceed_the_40_percent_ceiling() -> None:
    assert RiskLimits(max_position_weight=0.40).max_position_weight == 0.40
    with pytest.raises(ValueError):
        RiskLimits(max_position_weight=0.41)
    with pytest.raises(ValueError):
        RiskLimits(max_quote_age=timedelta(hours=2))


def test_intent_ids_are_stable_and_economic() -> None:
    assert intent_id(DAY, "s", "AAA", Side.BUY, 80) == intent_id(DAY, "s", "AAA", Side.BUY, 80)
    assert intent_id(DAY, "s", "AAA", Side.BUY, 80) != intent_id(DAY, "s", "AAA", Side.BUY, 81)


def test_reviewers_can_only_remove_or_shrink(tmp_path: Path) -> None:
    g = gate(tmp_path)
    assert plan(g, JudgeDecision()) == [("AAA", 80), ("BBB", 40)]
    assert plan(g, JudgeDecision(vetoes=frozenset({"AAA", "ZZZ"}))) == [("BBB", 40)]
    assert plan(g, JudgeDecision(gross_scale=0.5)) == [("AAA", 40), ("BBB", 20)]
    assert plan(g, JudgeDecision(pause=True)) == []
    assert plan(g, JudgeDecision(gross_scale=1.5)) == []  # invalid: treated as a pause
    assert plan(g, JudgeDecision(gross_scale=0.7)) == []


def test_targets_outside_the_tradable_universe_are_never_planned(tmp_path: Path) -> None:
    g = gate(tmp_path)
    result = g.plan(
        session=DAY,
        targets={"AAA": 0.04, "BF.B": 0.04},
        positions={"CCC": 10},
        prices={**PRICES, "BF.B": Decimal(40), "CCC": Decimal(30)},
        book_value=BOOK,
        judgment=JudgeDecision(),
        tradable=UNIVERSE,
    )
    assert [i.symbol for i in result.intents] == ["AAA"]
    assert result.rejected["BF.B"] == "outside_universe"
    assert result.rejected["CCC"] == "outside_universe"


def test_dust_is_dropped_unless_it_closes_a_position(tmp_path: Path) -> None:
    g = gate(tmp_path)
    # 0.0402 x 100k / 50 = 80 shares, already hold 79: a 1-share, $50 trade is dust.
    assert plan(g, JudgeDecision(), targets={"AAA": 0.0402}, positions={"AAA": 79}) == []
    # Exiting 5 shares ($250) is below the minimum but closes the position: kept.
    assert plan(g, JudgeDecision(), targets={}, positions={"AAA": 5}) == [("AAA", 5)]


def test_one_bad_name_does_not_stop_the_others(tmp_path: Path) -> None:
    g = gate(tmp_path)
    result = g.plan(
        session=DAY,
        targets={"AAA": 0.04, "BBB": 0.04},
        positions={},
        prices={"AAA": "not-a-price", "BBB": Decimal(100)},  # type: ignore[dict-item]
        book_value=BOOK,
        judgment=JudgeDecision(),
        tradable=UNIVERSE,
    )
    assert [i.symbol for i in result.intents] == ["BBB"]
    assert result.rejected["AAA"].startswith("invalid")


@pytest.mark.parametrize(
    ("verdict", "outcome"),
    [
        (None, "audit_missing"),
        (OrderVerdict(AuditAction.REJECT), "audit_reject"),
        (OrderVerdict(AuditAction.SHRINK, 81), "audit_invalid"),  # would grow the order
        (OrderVerdict(AuditAction.SHRINK, 80), "audit_invalid"),  # not strictly smaller
        (OrderVerdict(AuditAction.SHRINK, 0), "audit_invalid"),
        (OrderVerdict(AuditAction.SHRINK, 40.0), "audit_invalid"),  # type: ignore[arg-type]
        (OrderVerdict(AuditAction.APPROVE, 10), "audit_invalid"),
        ({"action": "approve"}, "audit_invalid"),  # not a verdict object
    ],
)
def test_bad_or_missing_verdicts_reject(verdict: object, outcome: str) -> None:
    item = intent()
    verdicts = {} if verdict is None else {item.intent_id: verdict}
    decision = OrderGate.enforce_audit([item], verdicts)
    assert decision.allowed == () and dict(decision.rejected) == {item.intent_id: outcome}


def test_shrink_reduces_quantity_and_unknown_ids_are_ignored() -> None:
    item = intent()
    verdicts = {
        item.intent_id: OrderVerdict(AuditAction.SHRINK, 20),
        "intent_invented": OrderVerdict(AuditAction.APPROVE),
    }
    (shrunk,) = OrderGate.enforce_audit([item], verdicts).allowed
    assert shrunk.quantity == 20 and shrunk.intent_id == item.intent_id


def test_hard_limits(tmp_path: Path) -> None:
    g = gate(tmp_path)
    too_big = intent("BBB", qty=110)  # $11,000 > $10,000 per order
    too_heavy = intent("AAA", qty=120)  # $6,000 = 6% > 5% of book
    fine = intent("AAA", qty=80)
    decision = g.risk_check(
        [too_big, too_heavy, fine], positions={}, prices=PRICES, book_value=BOOK
    )
    assert dict(decision.rejected) == {
        too_big.intent_id: "max_order_notional",
        too_heavy.intent_id: "position_weight",
    }
    assert decision.allowed == (fine,)


def test_session_cap_counts_existing_claims(tmp_path: Path) -> None:
    g = gate(tmp_path, max_orders_per_session=1)
    g.execute(
        [PricedOrder(intent("BBB", 40), "100.10")],
        lambda o: SubmitResult(SubmitStatus.SUBMITTED, "B1"),
    )
    decision = g.risk_check([intent()], positions={}, prices=PRICES, book_value=BOOK)
    assert dict(decision.rejected) == {intent().intent_id: "session_order_cap"}


def test_pricing_rules(tmp_path: Path) -> None:
    g = gate(tmp_path)
    buy, sell = intent("AAA"), intent("BBB", 40, Side.SELL)
    fresh = NOW - timedelta(seconds=30)
    pricing = g.price(
        [buy, sell],
        {
            "AAA": Quote("AAA", "49.98", "50.02", fresh),
            "BBB": Quote("BBB", "99.98", "100.02", fresh),
        },
    )
    assert {o.symbol: o.limit_text for o in pricing.orders} == {"AAA": "50.08", "BBB": "99.88"}
    stale = g.price([buy], {"AAA": Quote("AAA", "49.98", "50.02", NOW - timedelta(minutes=6))})
    assert dict(stale.withheld) == {buy.intent_id: "stale_quote"}
    future = g.price([buy], {"AAA": Quote("AAA", "49.98", "50.02", NOW + timedelta(minutes=1))})
    assert dict(future.withheld) == {buy.intent_id: "stale_quote"}
    gapped = g.price([buy], {"AAA": Quote("AAA", "52.0", "52.1", fresh)})  # +4% vs reference
    assert dict(gapped.withheld) == {buy.intent_id: "price_collar"}
    crossed = g.price([buy], {"AAA": Quote("AAA", "50.1", "50.0", fresh)})
    assert dict(crossed.withheld) == {buy.intent_id: "bad_quote"}
    wrong = g.price([buy], {"AAA": Quote("BBB", "49.98", "50.02", fresh)})
    assert dict(wrong.withheld) == {buy.intent_id: "bad_quote"}
    assert dict(g.price([buy], {}).withheld) == {buy.intent_id: "no_quote"}


def test_claim_is_written_before_place_is_called(tmp_path: Path) -> None:
    g = gate(tmp_path)
    order = PricedOrder(intent(), "50.08")
    seen: list[object] = []

    def place(o: PricedOrder) -> SubmitResult:
        seen.append(g.claims.get(o.intent_id))  # the claim must already be durable
        return SubmitResult(SubmitStatus.SUBMITTED, "B1")

    g.execute([order], place)
    assert seen and seen[0] is not None


def test_uncertain_submission_is_never_retried(tmp_path: Path) -> None:
    g = gate(tmp_path)
    pricing = Pricing((PricedOrder(intent(), "50.08"),))
    calls: list[PricedOrder] = []

    def place(order: PricedOrder) -> SubmitResult:
        calls.append(order)
        raise TimeoutError("no reply")

    first = g.execute(pricing, place)[intent().intent_id]
    assert first.sent and first.result is not None
    assert first.result.status is SubmitStatus.UNCERTAIN
    second = g.execute(pricing, place)[intent().intent_id]
    assert not second.sent and second.reason == "already_claimed"
    assert len(calls) == 1
    assert g.claims.latest_status(intent().intent_id) is SubmitStatus.UNCERTAIN


def test_odd_replies_become_uncertain(tmp_path: Path) -> None:
    g = gate(tmp_path)
    a, b = PricedOrder(intent(), "50.08"), PricedOrder(intent("BBB", 40), "100.10")
    replies = {a.intent_id: SubmitResult(SubmitStatus.SUBMITTED), b.intent_id: "ok"}
    out = g.execute([a, b], lambda o: replies[o.intent_id])  # type: ignore[arg-type,return-value]
    assert all(o.result and o.result.status is SubmitStatus.UNCERTAIN for o in out.values())


def test_one_failing_order_does_not_stop_the_batch(tmp_path: Path) -> None:
    g = gate(tmp_path)
    orders = [PricedOrder(intent("AAA"), "50.08"), PricedOrder(intent("BBB", 40), "100.10")]

    def place(order: PricedOrder) -> SubmitResult:
        if order.symbol == "AAA":
            raise ValueError("execution contract failed for this order")
        return SubmitResult(SubmitStatus.SUBMITTED, "B2")

    out = g.execute(orders, place)
    assert out[orders[1].intent_id].result == SubmitResult(SubmitStatus.SUBMITTED, "B2")
    assert out[orders[0].intent_id].result.status is SubmitStatus.UNCERTAIN  # type: ignore[union-attr]


def test_a_claim_store_failure_never_sends(tmp_path: Path) -> None:
    g = gate(tmp_path)

    class Broken(SQLiteClaimStore):
        def claim_if_absent(self, claim: object, session_cap: int | None = None) -> bool:
            raise OSError("disk full")

    g.claims = Broken(tmp_path / "other.sqlite")
    calls: list[PricedOrder] = []
    out = g.execute([PricedOrder(intent(), "50.08")], lambda o: calls.append(o))  # type: ignore[func-returns-value]
    assert calls == [] and not out[intent().intent_id].sent

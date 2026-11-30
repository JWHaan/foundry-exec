import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from skills.skill_wal_order_gate import (
    ClaimLog,
    Intent,
    Judgment,
    OrderGate,
    PricedOrder,
    Pricing,
    Quote,
    RiskLimits,
    Side,
    Status,
    SubmitResult,
    Verdict,
    intent_id,
)

DAY = date(2026, 11, 24)
NOW = datetime(2026, 11, 24, 14, 35, tzinfo=UTC)
PRICES = {"AAA": 50.0, "BBB": 100.0}


def gate(tmp_path: Path, **limits: object) -> OrderGate:
    return OrderGate(
        RiskLimits(**limits),  # type: ignore[arg-type]
        ClaimLog(tmp_path / "claims.sqlite"),
        "paper-001",
        clock=lambda: NOW,
    )


def intent(symbol: str = "AAA", qty: int = 80, side: Side = Side.BUY) -> Intent:
    return Intent(intent_id(DAY, "s", symbol, side, qty), DAY, symbol, side, qty, PRICES[symbol])


def test_position_limit_can_never_exceed_the_40_percent_ceiling() -> None:
    assert RiskLimits(max_position_weight=0.40).max_position_weight == 0.40
    with pytest.raises(ValueError):
        RiskLimits(max_position_weight=0.41)


def test_intent_ids_are_stable_and_economic() -> None:
    assert intent_id(DAY, "s", "AAA", Side.BUY, 80) == intent_id(DAY, "s", "AAA", Side.BUY, 80)
    assert intent_id(DAY, "s", "AAA", Side.BUY, 80) != intent_id(DAY, "s", "AAA", Side.BUY, 81)


def test_agents_can_only_remove_or_shrink(tmp_path: Path) -> None:
    g = gate(tmp_path)
    plan = {"session": DAY, "targets": {"AAA": 0.04, "BBB": 0.04}, "positions": {},
            "prices": PRICES, "book_value": 100_000.0}  # fmt: skip
    full = g.plan(**plan, judgment=Judgment())
    assert {(i.symbol, i.quantity) for i in full} == {("AAA", 80), ("BBB", 40)}
    vetoed = g.plan(**plan, judgment=Judgment(vetoes=frozenset({"AAA"})))
    assert [i.symbol for i in vetoed] == ["BBB"]
    half = g.plan(**plan, judgment=Judgment(gross_scale=0.5))
    assert {i.quantity for i in half} == {40, 20}
    assert g.plan(**plan, judgment=Judgment(pause=True)) == ()
    assert g.plan(**plan, judgment=Judgment(gross_scale=1.5)) == ()  # invalid: pause


@pytest.mark.parametrize(
    ("verdict", "outcome"),
    [
        (None, "audit_missing"),
        (Verdict("reject"), "audit_reject"),
        (Verdict("shrink", 81), "audit_invalid"),  # would grow the order
        (Verdict("shrink", 80), "audit_invalid"),  # not strictly smaller
        ({"verdict": "shrink", "shrink_qty": 40.0}, "audit_invalid"),  # not an integer
        (Verdict("approve", 10), "audit_invalid"),
        ({"verdict": "approve_all"}, "audit_invalid"),
    ],
)
def test_bad_or_missing_verdicts_reject(verdict: object, outcome: str) -> None:
    item = intent()
    verdicts = {} if verdict is None else {item.intent_id: verdict}
    decision = OrderGate.audit([item], verdicts)  # type: ignore[arg-type]
    assert decision.allowed == () and decision.rejected == {item.intent_id: outcome}


def test_shrink_reduces_quantity() -> None:
    item = intent()
    (shrunk,) = OrderGate.audit([item], {item.intent_id: Verdict("shrink", 20)}).allowed
    assert shrunk.quantity == 20 and shrunk.intent_id == item.intent_id


def test_hard_limits(tmp_path: Path) -> None:
    g = gate(tmp_path)
    too_big = intent("BBB", qty=110)  # $11,000 > $10,000 per order
    too_heavy = intent("AAA", qty=120)  # $6,000 = 6% > 5% of book
    fine = intent("AAA", qty=80)
    decision = g.risk_check(
        [too_big, too_heavy, fine], positions={}, prices=PRICES, book_value=100_000.0
    )
    assert decision.rejected == {
        too_big.intent_id: "max_order_notional",
        too_heavy.intent_id: "position_weight",
    }
    assert decision.allowed == (fine,)


def test_session_cap_counts_existing_claims(tmp_path: Path) -> None:
    g = gate(tmp_path, max_orders_per_session=1)
    g.claims.claim(PricedOrder(intent("BBB", 40), "100.10"), NOW, session_cap=1)
    decision = g.risk_check([intent()], positions={}, prices=PRICES, book_value=100_000.0)
    assert decision.rejected == {intent().intent_id: "session_order_cap"}


def test_pricing_rules(tmp_path: Path) -> None:
    g = gate(tmp_path)
    buy, sell = intent("AAA"), intent("BBB", 40, Side.SELL)
    fresh = NOW - timedelta(seconds=30)
    pricing = g.price(
        [buy, sell], {"AAA": Quote(49.98, 50.02, fresh), "BBB": Quote(99.98, 100.02, fresh)}
    )
    assert {o.intent.symbol: o.limit_price for o in pricing.orders} == {
        "AAA": "50.08",
        "BBB": "99.88",
    }
    stale = g.price([buy], {"AAA": Quote(49.98, 50.02, NOW - timedelta(minutes=6))})
    assert stale.withheld == {buy.intent_id: "stale_quote"}
    gapped = g.price([buy], {"AAA": Quote(52.0, 52.1, fresh)})  # +4% vs reference
    assert gapped.withheld == {buy.intent_id: "price_collar"}
    assert g.price([buy], {}).withheld == {buy.intent_id: "no_quote"}


def test_uncertain_submission_is_never_retried(tmp_path: Path) -> None:
    g = gate(tmp_path)
    pricing = Pricing((PricedOrder(intent(), "50.08"),))
    calls: list[dict[str, object]] = []

    def submit(arguments: dict[str, object]) -> SubmitResult:
        calls.append(arguments)
        raise TimeoutError("no reply")

    first = g.execute(pricing, submit)
    assert first[intent().intent_id].status is Status.UNCERTAIN  # type: ignore[union-attr]
    assert g.execute(pricing, submit) == {intent().intent_id: "already_claimed"}
    assert len(calls) == 1
    (row,) = g.claims.rows(DAY)
    assert row["status"] == "uncertain"


def test_submitted_without_an_order_id_is_uncertain(tmp_path: Path) -> None:
    g = gate(tmp_path)
    out = g.execute(
        Pricing((PricedOrder(intent(), "50.08"),)), lambda _: SubmitResult(Status.SUBMITTED)
    )
    assert out[intent().intent_id].status is Status.UNCERTAIN  # type: ignore[union-attr]


def test_confirm_allows_only_the_exact_order_once(tmp_path: Path) -> None:
    g = gate(tmp_path)
    fresh = NOW - timedelta(seconds=30)
    (order,) = g.price([intent()], {"AAA": Quote(49.98, 50.02, fresh)}).orders
    args = order.arguments("paper-001")
    assert g.confirm("sim_trade_modify_order", args)[0] is False
    assert g.confirm("sim_trade_input_order", {**args, "price": "50.09"}) == (
        False,
        "price does not match the approved order",
    )
    assert g.confirm("sim_trade_input_order", {**args, "market": True})[0] is False
    assert g.confirm("sim_trade_input_order", {**args, "remark": "x"})[0] is False
    assert g.confirm("sim_trade_input_order", {**args, "price": "50.080"}) == (True, "matched")
    assert g.confirm("sim_trade_input_order", args) == (False, "already_claimed")


def test_concurrent_claims_admit_exactly_one(tmp_path: Path) -> None:
    log = ClaimLog(tmp_path / "claims.sqlite")
    order = PricedOrder(intent(), "50.08")
    results: list[str | None] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        results.append(log.claim(order, NOW, session_cap=150))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(None) == 1 and results.count("already_claimed") == 7


def test_record_never_reopens_or_overwrites(tmp_path: Path) -> None:
    log = ClaimLog(tmp_path / "claims.sqlite")
    log.claim(PricedOrder(intent(), "50.08"), NOW, session_cap=150)
    log.record(intent().intent_id, SubmitResult(Status.SUBMITTED, "3146970"))
    with pytest.raises(ValueError):
        log.record(intent().intent_id, SubmitResult(Status.REJECTED_BY_BROKER))
    with pytest.raises(ValueError):
        log.record("intent_other", SubmitResult(Status.UNCERTAIN))

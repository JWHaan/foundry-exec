"""Claim first, send at most once, never retry, cancel only our own orders."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from foundry_exec.core.claims import ClaimRecord, ClaimStore, ResultRecord, SQLiteClaimStore
from foundry_exec.core.engine import (
    LOCK_HELD,
    CancelRefusedError,
    Engine,
    SessionReport,
    open_state_folder,
)
from foundry_exec.core.gate import OrderGate, RiskLimits
from foundry_exec.core.recon import Verdict
from foundry_exec.core.review import JudgeContext, JudgeDecision
from foundry_exec.core.store import EngineStatus
from foundry_exec.core.types import (
    Intent,
    PricedOrder,
    Side,
    SubmitResult,
    SubmitStatus,
)
from foundry_exec.testing.claimstore_conformance import FORBIDDEN_VERBS
from tests.invariants.helpers import MON, TUE, at, world


class ClaimsThatCannotWrite:
    """A claim store whose disk is full: reads work, ``claim_if_absent`` raises."""

    def __init__(self, inner: ClaimStore) -> None:
        self.inner = inner

    def claim_if_absent(self, claim: ClaimRecord, session_cap: int | None = None) -> bool:
        raise OSError("disk full")

    def append_result(self, intent_id: str, result: SubmitResult, at: object = None) -> None:
        raise AssertionError("no result can exist without a claim")

    def get(self, intent_id: str) -> ClaimRecord | None:
        return self.inner.get(intent_id)

    def claims(self, session: date | None = None) -> list[ClaimRecord]:
        return self.inner.claims(session)

    def results(self, intent_id: str) -> list[ResultRecord]:
        return self.inner.results(intent_id)

    def latest_status(self, intent_id: str) -> SubmitStatus | None:
        return self.inner.latest_status(intent_id)


def _order_from_claim(claim: ClaimRecord) -> PricedOrder:
    intent = Intent(
        claim.intent_id, claim.session, claim.symbol, claim.side, claim.quantity, claim.limit_price
    )
    return PricedOrder(intent, claim.limit_price)


def test_claim_is_durable_before_broker_call(tmp_path: Path) -> None:
    w = world(tmp_path)
    seen_at_send: list[ClaimRecord] = []
    place = w.broker.place

    def place_after_checking_the_disk(order: PricedOrder) -> SubmitResult:
        # A separate connection on the same file: the claim must already be committed.
        on_disk = SQLiteClaimStore(w.folder / "claims.sqlite", clock=w.clock)
        claim = on_disk.get(order.intent_id)
        assert claim is not None, "broker called before the claim was durable"
        assert on_disk.latest_status(order.intent_id) is SubmitStatus.CLAIMED
        assert (claim.symbol, claim.side, claim.quantity) == (
            order.symbol,
            order.side,
            order.quantity,
        )
        assert claim.limit_price == order.limit_price and claim.session == MON
        seen_at_send.append(claim)
        return place(order)

    w.broker.place = place_after_checking_the_disk  # type: ignore[method-assign]
    report = w.engine.run_session()
    assert report.status == "traded", report.summary()
    assert len(seen_at_send) == 3
    assert all(w.claims.latest_status(c.intent_id) is SubmitStatus.SUBMITTED for c in seen_at_send)

    # If the claim cannot be written, nothing is sent at all.
    w2 = world(tmp_path / "full-disk")
    w2.engine.claims = ClaimsThatCannotWrite(w2.engine.claims)
    w2.engine.gate.claims = w2.engine.claims
    report = w2.engine.run_session()
    assert w2.broker.place_calls == [] and w2.broker.orders == []
    assert report.outcomes and all(not o.sent for o in report.outcomes.values())
    assert all("claim failed" in o.reason for o in report.outcomes.values())


def test_claim_is_never_released(tmp_path: Path) -> None:
    w = world(tmp_path)
    w.broker.refuse(symbol="BBB")  # definitive refusal: no order exists
    w.broker.lose_reply_on(nth=1, raise_timeout=True)  # AAA: unclear outcome
    w.engine.run_session()
    claims = {c.symbol: c for c in w.claims.claims(MON)}
    assert set(claims) == {"AAA", "BBB", "CCC"}
    assert w.claims.latest_status(claims["AAA"].intent_id) is SubmitStatus.UNCERTAIN
    assert w.claims.latest_status(claims["BBB"].intent_id) is SubmitStatus.REJECTED_BY_BROKER

    # Through end of day, a new session and a restart, every claim stays, unchanged,
    # and stays won: claiming the same intent again never succeeds.
    w.broker.close_session(MON)
    w.clock.set(at(MON, 16, 30))
    w.engine.end_of_day()
    w.clock.set(at(TUE))
    engine = w.restart()
    engine.run_session()
    for claim in claims.values():
        assert engine.claims.get(claim.intent_id) == claim
        assert engine.claims.claim_if_absent(claim) is False
        assert (
            engine.gate.execute([_order_from_claim(claim)], w.broker.place)[claim.intent_id].reason
            == "already_claimed"
        )
    assert w.broker.place_calls.count(claims["BBB"].intent_id) == 1

    # No API releases a claim ...
    for kind in (ClaimStore, SQLiteClaimStore, OrderGate, Engine):
        public = [n for n in dir(kind) if not n.startswith("_")]
        assert not [n for n in public if any(v in n.lower() for v in FORBIDDEN_VERBS)], kind
    # ... and neither does raw SQL against the file.
    for statement in (
        "DELETE FROM claims",
        "UPDATE claims SET session = '2026-12-08'",
        "INSERT OR REPLACE INTO claims SELECT intent_id, '2026-12-08', account_id, symbol,"
        " side, quantity, limit_price, claimed_at FROM claims",
    ):
        with closing(sqlite3.connect(w.folder / "claims.sqlite")) as db:
            with pytest.raises(sqlite3.DatabaseError):
                db.execute(statement)
    assert len(engine.claims.claims(MON)) == 3


def test_at_most_one_send_per_intent(tmp_path: Path) -> None:
    w = world(tmp_path)
    first = w.engine.run_session()
    assert first.status == "traded"
    # Re-running the session (a cron double-fire) sends nothing new.
    w.clock.advance(timedelta(minutes=5))
    again = w.engine.run_session()
    assert again.status == "no_orders"
    assert len(w.broker.place_calls) == 3
    assert max(w.broker.sends_per_intent().values()) == 1

    # Eight engines (each with its own handle on the same claim file) race to send the
    # same order at the same instant: the broker sees it once.
    order = PricedOrder(
        Intent("intent-race", MON, "AAA", Side.BUY, 10, w.broker.prices["AAA"]),
        w.broker.prices["AAA"] * 2,
    )
    barrier = threading.Barrier(8)
    calls: list[str] = []
    lock = threading.Lock()

    def counting_place(o: PricedOrder) -> SubmitResult:
        with lock:
            calls.append(o.intent_id)
        return SubmitResult(SubmitStatus.SUBMITTED, f"race-{len(calls)}")

    def racer() -> None:
        store = SQLiteClaimStore(w.folder / "claims.sqlite", clock=w.clock)
        gate = OrderGate(RiskLimits(), store, "sim-acct", strategy="invariants", clock=w.clock)
        barrier.wait(30)
        gate.execute([order], counting_place)

    threads = [threading.Thread(target=racer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert calls == ["intent-race"]

    # The same intent twice in one batch is sent once.
    w2 = world(tmp_path / "batch")
    dup = PricedOrder(Intent("intent-dup", MON, "CCC", Side.BUY, 7, 80), 81)
    outcomes = w2.engine.gate.execute([dup, dup, dup], w2.broker.place)
    assert w2.broker.place_calls == ["intent-dup"] and list(outcomes) == ["intent-dup"]


def test_uncertain_result_is_never_retried(tmp_path: Path) -> None:
    # 1. The reply is lost after the broker created (and filled) the order.
    w = world(tmp_path)
    w.broker.lose_reply_on(nth=2, raise_timeout=True)
    report = w.engine.run_session()
    lost = w.broker.place_calls[1]
    assert w.claims.latest_status(lost) is SubmitStatus.UNCERTAIN
    assert report.outcomes[lost].summary.startswith("uncertain")
    assert report.guard[-1] == "post-trade clean"  # reconciliation found it by its tag
    for minutes in (5, 30, 90):
        w.clock.set(at(MON) + timedelta(minutes=minutes))
        w.broker.drift_prices(0.002)
        w.engine.run_session()
        assert (
            w.engine.gate.execute(
                [_order_from_claim(w.claims.get(lost))],  # type: ignore[arg-type]
                w.broker.place,
            )[lost].sent
            is False
        )
    assert w.broker.place_calls.count(lost) == 1
    assert w.broker.sends_per_intent()[lost] == 1
    assert w.claims.latest_status(lost) is SubmitStatus.UNCERTAIN  # never overwritten

    # 2. The reply is lost and no order exists. Nothing new goes out while the outcome is
    # unknown (a re-sized order would be a retry under another id); after the grace the
    # absence is a break, never a resend.
    w = world(tmp_path / "missing")
    w.broker.refuse(symbol="AAA")
    real_place = w.broker.place

    def refuse_then_time_out(order: PricedOrder) -> SubmitResult:
        real_place(order)
        raise TimeoutError("no reply")

    w.broker.place = refuse_then_time_out  # type: ignore[method-assign]
    w.engine.run_session()
    lost = next(c.intent_id for c in w.claims.claims(MON) if c.symbol == "AAA")
    sends = len(w.broker.place_calls)
    w.broker.set_prices({"AAA": 51})  # the next plan would size AAA differently
    w.clock.advance(timedelta(minutes=3))
    blocked = w.engine.run_session()
    assert blocked.status == "no_orders" and "uncertain" in blocked.reason
    assert len(w.broker.place_calls) == sends
    w.clock.advance(timedelta(minutes=10))
    assert w.engine.reconcile() is Verdict.SUSPEND
    assert w.broker.place_calls.count(lost) == 1


def test_cancel_only_claimed_orders(tmp_path: Path) -> None:
    w = world(tmp_path)
    w.broker.hold("AAA")  # our AAA order rests unfilled
    w.engine.run_session()
    ours = next(o for o in w.broker.orders if o.symbol == "AAA")
    rogue = w.broker.rogue_order("BBB", 5)
    foreign = w.broker.rogue_order("CCC", 5, client_tag="someone-elses-bot")
    lookalike = w.broker.rogue_order("CCC", 5, client_tag="intent_000000000000000000000000")

    for order_id in (rogue, foreign, lookalike, "no-such-order"):
        with pytest.raises(CancelRefusedError):
            w.engine.cancel(order_id)
    assert w.broker.cancel_calls == []
    assert w.kinds().count("cancel_refused") == 4
    untouched = {rogue, foreign, lookalike, ours.order_id}
    assert all(o.raw_status == "new" for o in w.broker.orders if o.order_id in untouched)

    result = w.engine.cancel(ours.order_id)
    assert result.status is SubmitStatus.SUBMITTED
    assert w.broker.cancel_calls == [ours.order_id]
    assert ours.raw_status == "canceled"

    # An exception from the broker is reported, never retried.
    def cancel_times_out(order_id: str) -> SubmitResult:
        raise TimeoutError("reply lost")

    w.broker.cancel = cancel_times_out  # type: ignore[method-assign]
    held = w.broker.rogue_order("AAA", 1, client_tag=ours.client_tag)
    assert w.engine.cancel(held).status is SubmitStatus.UNCERTAIN


# ------------------------------------------------- one run at a time, halts honoured


def test_overlapping_runs_on_one_state_folder_send_once(tmp_path: Path) -> None:
    """Two runs on the same state folder (cron overlapping a manual run): one trades,
    the other is skipped before reading anything. Without the run lock both passed the
    pre-trade checks and each sent its own, differently sized, order for the same name."""

    w = world(tmp_path)
    second = Engine(
        w.engine.strategy,
        w.broker,
        *open_state_folder(w.folder, clock=w.clock),
        clock=w.clock,
    )
    inside = threading.Event()
    release = threading.Event()
    original = w.broker.quotes

    def slow_quotes(symbols):  # type: ignore[no-untyped-def]
        quotes = original(symbols)  # AAA at 50: sizes to 80 shares
        inside.set()  # the first run is past its pre-trade reconcile and open-order checks
        assert release.wait(10)
        return quotes

    w.broker.quotes = slow_quotes  # type: ignore[method-assign]
    reports: list[SessionReport] = []
    first = threading.Thread(target=lambda: reports.append(w.engine.run_session()))
    first.start()
    assert inside.wait(10)
    w.broker.quotes = original  # type: ignore[method-assign]
    w.broker.set_prices({"AAA": 49})  # would size to 81: a different intent id
    overlapping = second.run_session()
    release.set()
    first.join(10)

    assert overlapping.status == "skipped" and overlapping.reason == LOCK_HELD
    assert [r.status for r in reports] == ["traded"]
    assert sorted(o.symbol for o in w.broker.orders) == ["AAA", "BBB", "CCC"]
    assert max(w.broker.sends_per_intent().values()) == 1
    assert w.broker.positions["AAA"] == 80  # not 80 + 81
    # Once the first run is done, the lock is free again.
    w.clock.advance(timedelta(minutes=1))
    assert second.run_session().reason == "nothing to trade"
    # A dry run writes nothing, so it never needs (or waits for) the lock.
    with w.state.run_lock() as held:
        assert held
        assert second.run_session(dry_run=True).status == "dry_run"
        assert second.run_session().reason == LOCK_HELD
        with pytest.raises(CancelRefusedError, match="run lock"):
            second.cancel(w.broker.orders[0].order_id)


def test_halt_raised_mid_run_stops_sends(tmp_path: Path) -> None:
    """Another process halts the engine while this run waits on its judge: nothing is
    claimed or sent after that, although the run's own halt check passed earlier."""

    def judge(ctx: JudgeContext) -> JudgeDecision:
        # A cron `foundry-exec reconcile` in another process finds a rogue order.
        _, other = open_state_folder(w.folder, clock=w.clock)
        other.halt(EngineStatus.KILLED, "reconcile in another process: unclaimed order")
        return JudgeDecision()

    w = world(tmp_path, judge=judge)
    report = w.engine.run_session()
    assert report.status == "halted" and report.reason.startswith("halted before sending")
    assert w.broker.place_calls == [] and w.claims.claims() == []
    assert {o.reason for o in report.outcomes.values()} == {"engine halted"}
    assert w.engine.status().status is EngineStatus.KILLED


def test_halt_between_two_sends_stops_the_rest(tmp_path: Path) -> None:
    w = world(tmp_path)
    original = w.broker.place

    def place_then_halt(order: PricedOrder) -> SubmitResult:
        result = original(order)
        _, other = open_state_folder(w.folder, clock=w.clock)
        other.halt(EngineStatus.SUSPENDED, "another process suspended the engine")
        return result

    w.broker.place = place_then_halt  # type: ignore[method-assign]
    report = w.engine.run_session()
    assert len(w.broker.place_calls) == 1  # the first order only
    assert sorted(o.reason for o in report.outcomes.values() if not o.sent) == [
        "engine halted",
        "engine halted",
    ]
    assert len(w.claims.claims()) == 1  # nothing claimed after the halt

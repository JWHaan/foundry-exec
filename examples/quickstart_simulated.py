"""Quickstart: one simulated trading week with foundry-exec. No accounts, keys or network.

    pip install foundry-exec            # or, in a clone of the repo: pip install -e .
    python examples/quickstart_simulated.py

Everything here is deterministic (seeded), so two runs print the same thing. State lives
in a temporary folder that is deleted at the end.

What you will see:

* Monday, a full day: preflight -> strategy -> reviewer (judge, then auditor) -> gate
  (size, limits, price) -> claim and send -> post-trade reconcile -> end-of-day reconcile.
* Tuesday: the broker creates an order but its reply is lost. The engine records the
  order UNCERTAIN and never resends it; reconciliation finds it by its intent id and
  books the fill.
* Wednesday: the strategy crashes. No orders are sent and nothing halts.
* Thursday: an order nobody claimed appears at the broker. The engine KILLs itself.
* Friday: the session refuses to trade until a named human calls ``resume``.

Then the audit log is printed and the invariants are checked. Each check raises
``AssertionError`` explicitly (``require``), so it also holds under ``python -O``.

To trade your own strategy, copy ``TrendStrategy``: implement ``name``, ``universe`` and
``target_weights(ctx)``. The engine does the rest. ``foundry-exec demo`` runs the same
week from the installed package (see ``foundry_exec/demo.py``; a test keeps the two
identical in output).
"""

from __future__ import annotations

import math
import random
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, TextIO

from foundry_exec import (
    ET,
    AuditAction,
    AuditContext,
    AuditDecision,
    ClaimStore,
    Engine,
    EngineStatus,
    InMemoryMarketData,
    JudgeContext,
    JudgeDecision,
    ManualClock,
    OrderVerdict,
    PricedOrder,
    SessionReport,
    Side,
    SimulatedBroker,
    StrategyContext,
    SubmitResult,
    SubmitStatus,
    format_events,
    intent_id,
    open_state_folder,
)

SEED = 7
SYMBOLS = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META")
WEEK = tuple(date(2026, 12, 7) + timedelta(days=i) for i in range(5))  # Mon..Fri
START_PRICE = {"AAPL": 230, "MSFT": 440, "NVDA": 140, "AMZN": 210, "GOOGL": 175, "META": 590}
#: Daily drift per name, so the trend signal is clear; seeded noise sits on top.
DRIFT = {"AAPL": 0.004, "MSFT": 0.003, "NVDA": 0.004, "AMZN": -0.003, "GOOGL": 0.002}
DRIFT["META"] = -0.002


def require(condition: object, message: str) -> None:
    """``assert``, but never stripped by ``python -O``: a failed check always raises."""

    if not condition:
        raise AssertionError(message)


# ------------------------------------------------------------------ market data


def synthetic_closes(seed: int = SEED) -> dict[str, dict[date, float]]:
    """Ninety days of seeded daily closes per symbol, ending the Friday before WEEK."""

    rng = random.Random(seed)
    closes: dict[str, dict[date, float]] = {}
    for symbol in SYMBOLS:
        price, series = float(START_PRICE[symbol]), {}
        day = WEEK[0] - timedelta(days=90)
        while day < WEEK[0]:
            if day.weekday() < 5:
                price *= 1 + DRIFT[symbol] + rng.gauss(0.0, 0.01)
                series[day] = round(price, 2)
            day += timedelta(days=1)
        closes[symbol] = series
    return closes


# ---------------------------------------------------------------------- strategy


@dataclass
class TrendStrategy:
    """Long 4% of the book in each name whose last close is above its 20-day mean.

    The strategy only describes the book it wants. The engine sizes, limits, prices,
    claims, sends and reconciles. ``crash_on`` makes it raise on one session, to show
    that a crashing strategy sends nothing and halts nothing.
    """

    universe: tuple[str, ...] = SYMBOLS
    lookback: int = 20
    weight: float = 0.04
    name: str = "trend"
    crash_on: date | None = field(default=None, repr=False)

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]:
        if ctx.session == self.crash_on:
            raise ZeroDivisionError("bug in the signal code")
        targets: dict[str, float] = {}
        for symbol in self.universe:
            closes = ctx.history(symbol, self.lookback)  # strictly before today
            if len(closes) == self.lookback and closes[-1] > sum(closes) / len(closes):
                targets[symbol] = self.weight
        return targets


# --------------------------------------------------------------------- reviewers
# Plain callables: typed context in, typed decision out. Here they are fixed rules; in
# production they could call a model (see foundry_exec.reviewers.openai_compat).

EARNINGS_THIS_WEEK = frozenset({"NVDA"})
MAX_ORDER_NOTIONAL = 3_000.0


def judge(ctx: JudgeContext) -> JudgeDecision:
    """Before sizing: veto names reporting earnings this week; keep full scale."""

    vetoes = frozenset(s for s in ctx.scope if s in EARNINGS_THIS_WEEK)
    return JudgeDecision(vetoes=vetoes, gross_scale=1.0, reason="no new risk into earnings")


def auditor(ctx: AuditContext) -> AuditDecision:
    """After sizing: shrink any order above $3,000 to fit; approve the rest.

    It answers for every intent id in ``ctx.scope``: an order left without a verdict
    would be rejected. The engine reports each shrink in the session report and in the
    audit log's ``plan`` event.
    """

    verdicts: dict[str, OrderVerdict] = {}
    for order in ctx.orders:
        price = float(order.reference_price)
        if order.quantity * price > MAX_ORDER_NOTIONAL:
            smaller = max(1, math.floor(MAX_ORDER_NOTIONAL / price))
            reason = f"over ${MAX_ORDER_NOTIONAL:,.0f}"
            verdicts[order.intent_id] = OrderVerdict(AuditAction.SHRINK, smaller, reason)
        else:
            verdicts[order.intent_id] = OrderVerdict(AuditAction.APPROVE)
    return AuditDecision(verdicts)


# ------------------------------------------------------------------------ broker


class ClaimCheckingBroker(SimulatedBroker):
    """The simulator, noting at each ``place`` call whether the order's claim is
    already in the durable claim store. "Claimed first" is then checked at send time,
    not after the fact."""

    def __init__(self, claims: ClaimStore, **options: Any) -> None:
        super().__init__(**options)
        self.claim_store = claims
        self.claimed_at_send: list[bool] = []

    def place(self, order: PricedOrder) -> SubmitResult:
        self.claimed_at_send.append(self.claim_store.get(order.intent_id) is not None)
        return super().place(order)


# ----------------------------------------------------------------------- the week


@dataclass(frozen=True)
class QuickstartResult:
    statuses: dict[str, str]
    lost_intent: str
    rogue_order: str
    orders_at_broker: int
    place_calls: int
    final_status: str


def run(folder: Path, out: TextIO | None = None) -> QuickstartResult:
    """Run the simulated week with state in ``folder``; print to ``out`` (stdout)."""

    stream = out if out is not None else sys.stdout

    def say(text: str = "") -> None:
        print(text, file=stream)

    def heading(text: str) -> None:
        say()
        say(f"=== {text} ===")

    def show(report: SessionReport) -> None:
        say(report.summary())

    closes = synthetic_closes()
    data = InMemoryMarketData(closes)
    clock = ManualClock(datetime.combine(WEEK[0], time(9, 45), ET))

    def open_prices(day: date) -> dict[str, float]:
        return {s: closes[s][max(d for d in closes[s] if d < day)] for s in SYMBOLS}

    def record_close(day: date) -> None:
        """The simulated broker's price at the close becomes that day's bar."""

        for symbol in SYMBOLS:
            closes[symbol][day] = float(broker.prices[symbol])
            data.set_series(symbol, closes[symbol])

    claims, state = open_state_folder(folder, clock=clock)
    broker = ClaimCheckingBroker(
        claims,
        account_id="sim-quickstart",
        cash=100_000,
        prices=open_prices(WEEK[0]),
        clock=clock,
        seed=SEED,
        fee_per_order="0.99",  # charged to cash, never reported on the order
    )
    strategy = TrendStrategy()
    engine = Engine(
        strategy, broker, claims, state, data=data, judge=judge, auditor=auditor, clock=clock
    )
    engine.initialise()  # adopt the broker account as the ledger baseline
    statuses: dict[str, str] = {}

    def start_day(day: date) -> None:
        if day != WEEK[0]:
            broker.advance_day((day - clock().date()).days)
            clock.set(datetime.combine(day, time(10, 0), ET))
            broker.set_prices(open_prices(day))
        else:
            clock.set(datetime.combine(day, time(10, 0), ET))

    def end_day(day: date) -> None:
        clock.set(datetime.combine(day, time(16, 30), ET))
        broker.drift_prices(0.01)
        broker.close_session(day)
        say(f"end of day: {engine.end_of_day().value}")
        record_close(day)

    say("foundry-exec quickstart: one simulated week, no accounts, keys or network")

    # -- Monday: a full, normal day ----------------------------------------------------
    mon = WEEK[0]
    heading(f"{mon:%a %d %b}: preflight, strategy, reviewers, gate, send, reconcile")
    clock.set(datetime.combine(mon, time(9, 45), ET))
    preflight = engine.preflight()
    say(preflight.summary())
    require(preflight.ok, "preflight must pass on a fresh simulated account")
    start_day(mon)
    say("(judge: veto names reporting earnings this week; auditor: shrink orders over $3,000)")
    report = engine.run_session()
    show(report)
    statuses["mon"] = report.status
    require(report.status == "traded", "Monday must trade")
    require(report.guard == ["pre-trade clean", "post-trade clean"], "Monday reconciles clean")
    require("NVDA" not in broker.positions, "the judge vetoed NVDA")
    require(report.shrunk, "the auditor shrank orders")
    cap = Decimal(MAX_ORDER_NOTIONAL)
    require(
        all(o.limit is not None and o.qty * o.limit <= cap for o in broker.orders),
        "no order above the auditor's cap",
    )
    end_day(mon)

    # -- Tuesday: the reply to one order is lost ----------------------------------------
    tue = WEEK[1]
    heading(f"{tue:%a %d %b}: the broker takes an order but the reply is lost")
    shocked = "AAPL"
    closes[shocked][mon] = round(closes[shocked][mon] * 0.85, 2)  # AAPL fell 15% Monday
    data.set_series(shocked, closes[shocked])
    start_day(tue)
    held = int(broker.positions[shocked])
    lost = intent_id(tue, strategy.name, shocked, Side.SELL, held)  # ids are stable
    broker.lose_reply_on(intent_id=lost, raise_timeout=True)
    say(f"(news: {shocked} fell 15% on Monday; the exit order's reply will be lost)")
    report = engine.run_session()
    show(report)
    statuses["tue"] = report.status
    lost_result = report.outcomes[lost].result
    require(
        lost_result is not None and lost_result.status is SubmitStatus.UNCERTAIN,
        "the lost reply is UNCERTAIN",
    )
    require(report.guard[-1] == "post-trade clean", "reconciliation found it by its tag")
    clock.advance(timedelta(minutes=15))
    again = engine.run_session()  # a rerun must not resend the uncertain order
    say(f"rerun 15 minutes later: {again.status} ({again.reason})")
    require(
        broker.place_calls.count(lost) == 1 and broker.sends_per_intent()[lost] == 1,
        "the uncertain order was sent once",
    )
    fills = {f.intent_id for f in state.ledger(claims).fills}
    require(lost in fills, "the lost order's fill is committed to the ledger")
    say(f"(reconciliation matched {lost} by its tag and booked its fill; sent once)")
    require(broker.positions.get(shocked, 0) == 0, "the exit filled")
    end_day(tue)

    # -- Wednesday: the strategy crashes ------------------------------------------------
    wed = WEEK[2]
    heading(f"{wed:%a %d %b}: the strategy crashes")
    strategy.crash_on = wed
    start_day(wed)
    sent_before = len(broker.place_calls)
    report = engine.run_session()
    show(report)
    statuses["wed"] = report.status
    require(report.status == "strategy_error", "the crash is a strategy error")
    require(len(broker.place_calls) == sent_before, "no orders")
    require(engine.status().status is EngineStatus.ACTIVE, "no halt")
    strategy.crash_on = None
    end_day(wed)

    # -- Thursday: an order nobody claimed appears at the broker ------------------------
    thu = WEEK[3]
    heading(f"{thu:%a %d %b}: an order nobody claimed appears at the broker")
    start_day(thu)
    rogue = broker.rogue_order("NVDA", 25, Side.BUY)
    say(f"(someone placed order {rogue} by hand in the broker's app)")
    report = engine.run_session()
    show(report)
    statuses["thu"] = report.status
    require(report.status == "halted", "the unclaimed order halts the session")
    require(engine.status().status is EngineStatus.KILLED, "the unclaimed order KILLs")
    end_day(thu)

    # -- Friday: still halted until a named human resumes --------------------------------
    fri = WEEK[4]
    heading(f"{fri:%a %d %b}: halted until a human resumes")
    start_day(fri)
    report = engine.run_session()
    show(report)
    statuses["fri_before_resume"] = report.status
    require(report.status == "halted", "automation never clears a halt")
    say("(the operator checks the broker: the stray order expired unfilled; ledger matches)")
    engine.resume(by="operator", reason="stray NVDA order expired unfilled; ledger matches")
    require(engine.status().status is EngineStatus.ACTIVE, "resume makes the engine ACTIVE")
    report = engine.run_session()
    show(report)
    statuses["fri_after_resume"] = report.status
    require(report.guard[0] == "pre-trade clean", "after resume the pre-trade reconcile is clean")
    end_day(fri)

    # -- the audit log and the invariants -----------------------------------------------
    heading("audit log")
    say(format_events(state.events(), width=110))

    heading("invariants")
    claimed = {c.intent_id for c in claims.claims()}
    tags = [o.client_tag for o in broker.orders]
    unclaimed = [o.order_id for o in broker.orders if o.client_tag not in claimed]
    checks = {
        "every order the engine sent was claimed first": len(broker.claimed_at_send)
        == len(broker.place_calls)
        > 0
        and all(broker.claimed_at_send),
        "no intent reached the broker twice": len(broker.place_calls)
        == len(set(broker.place_calls))
        and max(broker.sends_per_intent().values()) == 1,
        "the lost reply was recorded UNCERTAIN and never resent": SubmitStatus.UNCERTAIN
        in [r.status for r in claims.results(lost)]
        and broker.place_calls.count(lost) == 1,
        "the only unclaimed broker order is the injected one": unclaimed == [rogue],
        "the halt was cleared only by a named human": [
            e.detail.get("by") for e in state.events() if e.kind == "resume"
        ]
        == ["operator"],
        "reconciled pre-trade, post-trade and at end of day": {
            "pre_trade",
            "post_trade",
            "end_of_day",
        }
        <= {e.kind for e in state.events()},
    }
    for text, ok in checks.items():
        say(f"  {'ok  ' if ok else 'FAIL'} {text}")
    failed = [text for text, ok in checks.items() if not ok]
    require(not failed, f"invariants failed: {'; '.join(failed)}")
    final = engine.status().status.value
    say(f"\nfinal status {final}; {len(tags)} broker orders, {len(broker.place_calls)} sends")
    return QuickstartResult(
        statuses=statuses,
        lost_intent=lost,
        rogue_order=rogue,
        orders_at_broker=len(tags),
        place_calls=len(broker.place_calls),
        final_status=final,
    )


def main(keep: str | Path | None = None, out: TextIO | None = None) -> QuickstartResult:
    """Run the week in a temporary folder, or in ``keep`` to inspect it afterwards."""

    if keep is not None:
        return run(Path(keep), out)
    with tempfile.TemporaryDirectory(prefix="foundry-exec-demo-") as tmp:
        return run(Path(tmp), out)


if __name__ == "__main__":
    main()  # exits 0 when every invariant holds; an AssertionError otherwise

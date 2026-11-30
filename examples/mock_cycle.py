"""A full mock cycle, offline: agents advise, code decides, the broker is reconciled.

Run from ``reusable/``:

    python -m examples.mock_cycle

Nothing here touches a network. The broker is ``FakeMoomoo``; agent outputs are the
parsed payloads their submit tools would return. The run asserts, at the end, that the
broker never holds an order the ledger did not claim and that no intent reached the
broker twice.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from skills.skill_moomoo_mcp_adapter import MoomooPaperAdapter
from skills.skill_recon_guard import (
    ET,
    Claim,
    Fill,
    LedgerState,
    ReconGuard,
    SessionCalendar,
    Verdict,
    explain,
)
from skills.skill_recon_guard import Side as ReconSide
from skills.skill_wal_order_gate import (
    ClaimLog,
    Judgment,
    OrderGate,
    Quote,
    RiskLimits,
    Status,
    SubmitResult,
)

from examples.fake_moomoo import FakeMoomoo

ACC = "paper-001"
DAY1, DAY2 = date(2026, 11, 24), date(2026, 11, 25)
CALENDAR = SessionCalendar({DAY1: time(16, 0), DAY2: time(16, 0)})
BOOK = 100_000.0
#: Reference prices (previous close) and the code signal's target weights.
PRICES = {"AAA": 50.0, "BBB": 120.0, "CCC": 80.0, "DDD": 200.0, "FFF": 25.0,
          "XXX": 40.0, "YYY": 75.0, "ZZZ": 150.0}  # fmt: skip
TARGETS = {"AAA": 0.04, "BBB": 0.04, "CCC": 0.04, "DDD": 0.04, "FFF": 0.04,
           "YYY": -0.04, "ZZZ": -0.04}  # fmt: skip


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


def log(step: str, message: str) -> None:
    print(f"[{step}] {message}")


@dataclass
class Outcome:
    s1_intents: int
    audit_rejected: dict[str, str]
    withheld: dict[str, str]
    execution: dict[str, str]
    duplicate_attempt: dict[str, str]
    verdicts: dict[str, str]
    adjustments: list[str]
    broker_orders: int
    unclaimed_orders: int
    max_orders_per_intent: int


def run(workdir: Path) -> Outcome:
    clock = Clock(datetime.combine(DAY1, time(9, 35), ET))
    broker = FakeMoomoo(
        acc_id=ACC,
        clock=clock,
        cash=BOOK,
        quotes={s: (round(p - 0.02, 2), round(p + 0.02, 2)) for s, p in PRICES.items()},
        refuse_shorts={"YYY"},  # like the 11-24 REIT shorts: refused, no order created
        lose_reply={"ZZZ"},  # the order lands, the reply is lost
    )
    adapter = MoomooPaperAdapter(broker, acc_id=ACC, clock=clock)
    adapter.verify_account()
    gate = OrderGate(RiskLimits(), ClaimLog(workdir / "claims.sqlite"), ACC, clock=clock)
    guard = ReconGuard(CALENDAR)
    ledger = LedgerState(ACC, (), BOOK, clock.now - timedelta(hours=1))

    # S2/S3: researcher veto on CCC, accepted by the PM; PM keeps full scale.
    judgment = Judgment(vetoes=frozenset({"CCC"}), gross_scale=1.0, pause=False)
    intents = gate.plan(
        session=DAY1, targets=TARGETS, positions={}, prices=PRICES, book_value=BOOK,
        judgment=judgment,
    )  # fmt: skip
    by_symbol = {i.symbol: i for i in intents}
    log("S4", f"code planned {len(intents)} intents: " + ", ".join(
        f"{i.side.value} {i.quantity} {i.symbol}" for i in intents))  # fmt: skip

    # S5: the auditor's verdicts. DDD's "shrink" asks for MORE shares: the gate rejects it.
    verdicts: dict[str, Any] = {
        by_symbol["AAA"].intent_id: {"verdict": "approve"},
        by_symbol["BBB"].intent_id: {"verdict": "shrink", "shrink_qty": 20},
        by_symbol["DDD"].intent_id: {"verdict": "shrink", "shrink_qty": 50},
        by_symbol["FFF"].intent_id: {"verdict": "approve"},
        by_symbol["YYY"].intent_id: {"verdict": "approve"},
        by_symbol["ZZZ"].intent_id: {"verdict": "approve"},
    }
    audited = gate.audit(intents, verdicts)
    log("S5", f"audit allowed {len(audited.allowed)}, rejected {dict(audited.rejected)}")

    # S6: hard limits, then prices from live quotes. FFF's quote is 20 minutes old.
    checked = gate.risk_check(audited.allowed, positions={}, prices=PRICES, book_value=BOOK)
    quotes = {
        s: Quote(b, a, clock.now - timedelta(seconds=30)) for s, (b, a) in broker.quotes.items()
    }
    quotes["FFF"] = Quote(*broker.quotes["FFF"], clock.now - timedelta(minutes=20))
    pricing = gate.price(checked.allowed, quotes)
    log("S6", f"priced {len(pricing.orders)}, withheld {dict(pricing.withheld)}")

    # S7: claim, then send each order once.
    def submit(arguments: dict[str, object]) -> SubmitResult:
        result = adapter.place_limit_order(arguments)
        return SubmitResult(Status(result.status), result.order_id, result.message)

    executed = gate.execute(pricing, submit)
    execution = {
        intent: (r.status.value if isinstance(r, SubmitResult) else r)
        for intent, r in executed.items()
    }
    log("S7", "results " + ", ".join(f"{k[-6:]}={v}" for k, v in execution.items()))
    # A crashed-and-restarted run tries the same orders again: every claim refuses.
    clock.now += timedelta(minutes=1)
    again = gate.execute(pricing, submit)
    duplicate = {k: (v if isinstance(v, str) else v.status.value) for k, v in again.items()}
    log("S7", f"restart re-attempt: {sorted(set(duplicate.values()))}")

    # S8: sync the ledger from the claim log and the broker, then reconcile.
    clock.now += timedelta(minutes=1)
    claims = tuple(
        Claim(
            intent_id=str(row["intent_id"]),
            symbol=str(row["symbol"]),
            side=ReconSide(str(row["side"])),
            quantity=float(row["quantity"]),  # type: ignore[arg-type]
            session=date.fromisoformat(str(row["session"])),
            claimed_at=datetime.fromisoformat(str(row["claimed_at"])),
        )
        for row in gate.claims.rows()
    )
    snapshot = adapter.snapshot(DAY1)
    fills = tuple(
        Fill(o.order_id, o.text, o.filled_quantity, o.filled_quantity * (o.avg_fill_price or 0),
             snapshot.observed_at)
        for o in snapshot.orders if o.filled_quantity > 0
    )  # fmt: skip
    ledger = LedgerState(ACC, (), BOOK, ledger.baseline_at, claims, fills)
    results: dict[str, str] = {}
    adjustments: list[str] = []

    def check(label: str, at: datetime, session: date) -> None:
        nonlocal ledger
        clock.now = at
        result = guard.check(ledger, adapter.snapshot(session), at)
        for item in result.adjustments:
            ledger = ledger.with_adjustment(item)
            adjustments.append(f"{item.kind} {item.amount:.2f}")
        results[label] = result.verdict.value
        log(label, explain(result).replace("\n", "\n      "))

    check("S8", clock.now, DAY1)
    check("EOD", datetime.combine(DAY1, time(16, 20), ET), DAY1)

    # Next morning: overnight short financing hit cash; yesterday's refused YYY claim
    # has no order. Neither may halt the pre-trade guard.
    charge = broker.charge_financing(0.06, 1)
    log("overnight", f"broker booked ${charge:.2f} short financing to cash, no order")
    check("GUARD day 2", datetime.combine(DAY2, time(7, 33), ET), DAY2)

    # Failure drills: an unexplained cash drop suspends; an unauthorised order kills.
    broker.cash -= 250.0
    check("drill: $250 drop", datetime.combine(DAY2, time(7, 40), ET), DAY2)
    broker.cash += 250.0
    broker.inject_order("AAA", 10)
    check("drill: rogue order", datetime.combine(DAY2, time(7, 45), ET), DAY2)

    claimed = {c.intent_id for c in claims}
    texts = [o["text"] for o in broker.orders]
    outcome = Outcome(
        s1_intents=len(intents),
        audit_rejected=dict(audited.rejected),
        withheld=dict(pricing.withheld),
        execution=execution,
        duplicate_attempt=duplicate,
        verdicts=results,
        adjustments=adjustments,
        broker_orders=len(broker.orders),
        unclaimed_orders=sum(1 for t in texts if t not in claimed),
        max_orders_per_intent=max((texts.count(t) for t in claimed), default=0),
    )
    # The invariants this package exists to protect.
    assert outcome.unclaimed_orders == 1, "only the injected drill order is unclaimed"
    assert outcome.max_orders_per_intent <= 1, "no intent may reach the broker twice"
    assert set(duplicate.values()) == {"already_claimed"}
    assert results["S8"] == results["EOD"] == results["GUARD day 2"] == Verdict.CLEAN.value
    assert results["drill: $250 drop"] == Verdict.SUSPEND.value
    assert results["drill: rogue order"] == Verdict.KILL.value
    log("result", "all invariants hold: every broker order was claimed first, none sent twice")
    return outcome


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp))


if __name__ == "__main__":
    main()

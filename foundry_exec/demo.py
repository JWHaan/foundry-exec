"""Five offline trading days: a strategy you brought, the safety layer around it.

    foundry-exec demo        (or: python -m foundry_exec.demo)

The broker is an in-memory paper simulator that charges an unreported $0.99 per order.
Over the week the demo injects the failures that matter and shows what the engine does:

* Day 1 Mon: normal session. Fees are explained and booked; reconciliation is CLEAN.
* Day 2 Tue: a held name falls 12%, so the strategy exits it. That order reaches the
  broker but its reply is lost. The engine records it as uncertain and never
  resends; reconciliation finds it by its intent id.
* Day 3 Wed: the strategy's data source fails. No orders; nothing halts.
* Day 4 Thu: an order nobody authorised appears at the broker. The pre-trade guard
  KILLS the engine before the strategy even runs.
* Day 5 Fri: still halted, so nothing trades, until a human resumes; then it trades.
"""

from __future__ import annotations

import random
import tempfile
from datetime import date, datetime, time, timedelta
from pathlib import Path

from foundry_exec.brokers.paper import PaperBroker
from foundry_exec.core.recon import ET
from foundry_exec.engine import Engine
from foundry_exec.examples import SmaTrend
from foundry_exec.store import StateStore
from foundry_exec.strategy import InMemoryMarketData

SYMBOLS = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META")
WEEK = [date(2026, 12, 7) + timedelta(days=i) for i in range(5)]


class Clock:
    def __init__(self) -> None:
        self.now = datetime.combine(WEEK[0], time(10, 0), ET)

    def __call__(self) -> datetime:
        return self.now


def synthetic_closes(seed: int = 7) -> dict[str, list[tuple[date, float]]]:
    rng = random.Random(seed)
    start = {"AAPL": 230.0, "MSFT": 440.0, "NVDA": 140.0, "AMZN": 210.0, "GOOGL": 175.0, "META": 590.0}
    out: dict[str, list[tuple[date, float]]] = {}
    for symbol, price in start.items():
        day, series = WEEK[0] - timedelta(days=90), []
        drift = rng.uniform(-0.002, 0.003)
        while day <= WEEK[-1]:
            if day.weekday() < 5:
                price *= 1 + drift + rng.gauss(0, 0.012)
                series.append((day, round(price, 2)))
            day += timedelta(days=1)
        out[symbol] = series
    return out


class FlakyData(InMemoryMarketData):
    fail_on: date | None = None

    def closes(self, symbol: str, end: date, bars: int):  # type: ignore[no-untyped-def]
        if end == self.fail_on:
            raise ConnectionError("market data provider timed out")
        return super().closes(symbol, end, bars)


def run(folder: Path, *, quiet: bool = False) -> dict[str, object]:
    say = (lambda *_: None) if quiet else print
    clock = Clock()
    closes = synthetic_closes()
    data = FlakyData(closes)
    by_day = {s: dict(series) for s, series in closes.items()}

    def open_prices(day: date) -> dict[str, float]:
        prior = [d for d in sorted(by_day["AAPL"]) if d < day][-1]
        return {s: by_day[s][prior] for s in SYMBOLS}

    broker = PaperBroker(account_id="paper-demo", cash=100_000.0, fee_per_order=0.99, clock=clock)
    broker.set_prices(open_prices(WEEK[0]))
    store = StateStore(folder)
    engine = Engine(SmaTrend(universe=SYMBOLS), broker, store, data=data, clock=clock)
    engine.initialise()
    statuses: dict[str, str] = {}

    for n, day in enumerate(WEEK, start=1):
        clock.now = datetime.combine(day, time(10, 0), ET)
        broker.set_prices(open_prices(day))
        broker.lose_next_replies = 1 if n == 2 else 0
        if n == 2:  # a held name falls 12% on Monday: the trend strategy exits it
            held = sorted(broker.positions)[0]
            monday = WEEK[0]
            by_day[held][monday] = round(by_day[held][monday] * 0.88, 2)
            data.bars[held][:] = sorted(by_day[held].items())  # type: ignore[index]
            broker.set_prices(open_prices(day))
            say(f"(news: {held} fell 12% on Monday)")
        data.fail_on = day if n == 3 else None
        say(f"\n=== Day {n} {day:%a %d %b} ===")
        if n == 4:
            broker.inject_order("NVDA", 25)
            say("(someone placed an order at the broker by hand)")
        report = engine.run_session()
        say(report.summary())
        statuses[f"day{n}"] = report.status
        if n == 5 and report.status == "halted":
            say("\n(owner checks the broker, cancels the stray order, then resumes)")
            store.resume(by="owner", reason="stray NVDA order cancelled at broker; ledger matches")
            report = engine.run_session()
            say(report.summary())
            statuses["day5_after_resume"] = report.status
        clock.now = datetime.combine(day, time(16, 30), ET)
        broker.close_session(day)
        if n != 4:
            engine.reconcile("end_of_day")

    claimed = {str(r["intent_id"]) for r in store.claims.rows()}
    texts = [str(o["text"]) for o in broker.orders]
    unclaimed = [t for t in texts if t not in claimed]
    resent = max((texts.count(t) for t in claimed), default=0)
    say(f"\nbroker orders: {len(texts)}  claimed first: {len(texts) - len(unclaimed)}"
        f"  unauthorised: {len(unclaimed)} (the injected one)  max sends per intent: {resent}")  # fmt: skip
    assert len(unclaimed) == 1, "only the injected order may be unclaimed"
    assert resent <= 1, "no intent may reach the broker twice"
    say("invariants hold: every order the engine sent was claimed first, none sent twice")
    return {"statuses": statuses, "orders": len(texts), "unclaimed": len(unclaimed), "max_resend": resent}


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp))


if __name__ == "__main__":
    main()

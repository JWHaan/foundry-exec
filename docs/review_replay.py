"""Offline observations for the 0.1.0 review. Run `python -m docs.review_replay`.

Run from a source checkout (uses its existing test fixtures). Each case gets its
own disposable directory. No configured account, credentials or network is used.
Print observations rather than asserting that today's defects must keep working.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from foundry_exec import (
    AuditAction,
    AuditDecision,
    EngineState,
    JudgeDecision,
    OrderVerdict,
    RiskLimits,
    SimulatedBroker,
    cli,
)
from foundry_exec.adapters.alpaca import AlpacaPaperBroker
from foundry_exec.config import STARTER_CONFIG, STARTER_STRATEGY
from tests.fakes.fake_alpaca import FakeAlpaca
from tests.invariants.helpers import MON, TUE, Targets, at, world


def command(command_name, config, *extra):
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return cli.main([command_name, "--config", str(config), *extra])


def exposure(root):
    w = world(
        root,
        Targets({"BBB": 0.04}),
        cash=96000,
        positions={"AAA": 80},
        limits=RiskLimits(max_gross=0.05, max_net=0.05),
    )
    w.broker.refuse(symbol="AAA")
    report = w.engine.run_session()
    gross = sum(abs(q) * w.broker.prices[s] for s, q in w.broker.positions.items())
    print("R1:", "gross at reference marks", gross, "/ starting equity", report.book_value)
    print("   ", [o.summary for o in report.outcomes.values()], report.guard)


def simulated_persistence(root):
    config = root / "engine.toml"
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        command("init", config)
        saved = cli.persist_broker
        account = root / "foundry-state" / "simulated_broker.json"
        intervened = False

        def interleave(cfg, broker):
            nonlocal intervened
            if not intervened:
                intervened = True
                # Pause the older reconcile at its save and finish a run in between.
                code = command("run", config)
                print_to_caller.append((code, len(json.loads(account.read_text())["orders"])))
            saved(cfg, broker)

        print_to_caller = []
        with patch.object(cli, "persist_broker", side_effect=interleave):
            older = command("reconcile", config)
        remaining = len(json.loads(account.read_text())["orders"])
        print("R2: run (exit, persisted orders)", print_to_caller, "older reconcile exit", older)
        print(
            "    orders after older save",
            remaining,
            "next reconcile exit",
            command("reconcile", config),
        )


def catch_up(root):
    strategy = Targets({"AAA": 0.04})
    w = world(root, strategy)
    w.broker.hold("AAA")
    w.engine.run_session()
    w.broker.reject(w.broker.orders[0].order_id)
    w.clock.set(at(TUE))
    strategy.targets = {"BBB": 0.04}
    snapshot = w.broker.snapshot

    def corrected_history(day):
        snap = snapshot(day)
        if day == MON:
            order = snap.orders[0]
            return replace(snap, orders=(replace(order, qty=order.qty + 1),))
        return snap

    with patch.object(w.broker, "snapshot", side_effect=corrected_history):
        old = w.engine.guard.reconcile(w.state.ledger(w.claims), corrected_history(MON), w.clock())
        report = w.engine.run_session()
    print("R3: old snapshot", old.verdict.value, [b.type.value for b in old.breaks])
    print("    next run", report.status, report.guard, "state", w.engine.status().status.value)


def hours(root):
    w = world(root / "early", start=at(MON, 8))
    print("R4: 08:00 ET preflight", w.engine.preflight().ok, "run", w.engine.run_session().status)
    w = world(root / "late", start=at(MON, 15, 59))

    def slow_judge(_):
        w.clock.advance(timedelta(minutes=2))
        return JudgeDecision()

    w.engine.judge = slow_judge
    report = w.engine.run_session()
    print(
        "    clock after judge",
        w.clock().isoformat(),
        "broker calls",
        len(w.broker.place_calls),
        report.status,
    )


def alpaca(_root):
    def quoted_at(micros):
        def clock():
            return at(MON).replace(microsecond=micros)

        fake = FakeAlpaca(clock)
        broker = AlpacaPaperBroker("key", "secret", transport=fake, clock=clock)
        return sorted(broker.quotes(["AAA"]))

    print("R5: whole-second quotes", quoted_at(0), "fractional-second quotes", quoted_at(123456))


def partial_state(root):
    state = EngineState(root / "state.sqlite", clock=lambda: at(MON))
    state.initialise(SimulatedBroker(clock=lambda: at(MON)).snapshot(MON))
    claims = root / "claims.sqlite"
    before = claims.exists()
    with redirect_stdout(io.StringIO()):
        code = cli.main(["status", "--state", str(root)])
    print("R6: claims file before status", before, "after", claims.exists(), "exit", code)


def reporting(root):
    w = world(root / "quotes", Targets({"AAA": 0.04}))
    w.broker.stale_quotes("AAA", timedelta(minutes=30))
    report = w.engine.run_session()
    print(
        "R7: stale unheld target",
        report.reason,
        report.rejected,
        "exit",
        cli.session_exit_code(report, w.state),
    )
    w = world(root / "claims")
    with patch.object(w.claims, "claim_if_absent", side_effect=OSError("storage unavailable")):
        report = w.engine.run_session()
    print(
        "    claim write fault",
        report.status,
        "sends",
        len(w.broker.place_calls),
        "exit",
        cli.session_exit_code(report, w.state),
    )


def readiness(root):
    config = root / "engine.toml"
    config.write_text(STARTER_CONFIG)
    (root / "my_strategy.py").write_text(STARTER_STRATEGY)
    with patch.object(cli, "command_clock", return_value=lambda: at(MON)):
        print("R8: missing state: check", command("check", config), "run", command("run", config))
        config.write_text('state = "no-strategy"\n[broker]\nkind = "simulated"\n')
        command("init", config)
        print(
            "    no strategy: preflight",
            command("preflight", config),
            "run",
            command("run", config),
        )


def late_fee(root):
    w = world(root, Targets({"AAA": 0.04}), fee="0.99")
    w.broker.hold("AAA")
    w.engine.run_session()
    w.clock.set(at(MON, 15))
    w.broker.fill(w.broker.orders[0].order_id)
    w.clock.set(at(TUE))
    result = w.engine.end_of_day()
    ledger = w.state.ledger(w.claims)
    print(
        "R9: verdict",
        result.value,
        "fills",
        len(ledger.fills),
        "fees",
        [a.amount for a in ledger.adjustments if a.kind == "fee"],
        "settled",
        sorted(w.state.settled_sessions()),
    )


def audit_scope(root):
    sizes = []

    def audit(ctx):
        sizes.append((len(ctx.orders), len(ctx.positions), len(ctx.prices)))
        return AuditDecision({i.intent_id: OrderVerdict(AuditAction.APPROVE) for i in ctx.orders})

    w = world(root, positions={"AAA": 1, "BBB": 1}, max_review_items=1, auditor=audit)
    w.engine.run_session(dry_run=True)
    print("R10: auditor (orders, positions, prices) per call", sizes)


def main():
    for probe in (
        exposure,
        simulated_persistence,
        catch_up,
        hours,
        alpaca,
        partial_state,
        reporting,
        readiness,
        late_fee,
        audit_scope,
    ):
        with TemporaryDirectory(prefix="foundry-review-") as folder:
            probe(Path(folder))


if __name__ == "__main__":
    main()

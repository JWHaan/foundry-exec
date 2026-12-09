"""``foundry-exec``: run your strategy through the safety layer.

    foundry-exec demo                                   # offline, no keys
    foundry-exec check                                  # read-only Alpaca paper check
    foundry-exec init      --state ./state
    foundry-exec run       --state ./state --strategy my_strategy.py:MyStrategy [--dry-run]
    foundry-exec reconcile --state ./state
    foundry-exec status    --state ./state
    foundry-exec resume    --state ./state --by "your name" --reason "reconciled by hand"

``run``, ``init``, ``reconcile`` and ``check`` use Alpaca paper trading and read
``APCA_API_KEY_ID`` / ``APCA_API_SECRET_KEY`` from the environment.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

from foundry_exec.core.gate import RiskLimits

from foundry_exec.broker import BrokerError
from foundry_exec.engine import Engine
from foundry_exec.store import StateError, StateStore
from foundry_exec.strategy import InMemoryMarketData, Strategy, load_csv


def load_strategy(spec: str) -> Strategy:
    """``path/to/file.py:ClassName`` or ``package.module:ClassName``; built with no args."""

    target, _, attr = spec.rpartition(":")
    if not target or not attr:
        raise SystemExit("--strategy must look like my_strategy.py:MyStrategy")
    if target.endswith(".py"):
        path = Path(target).resolve()
        module_spec = importlib.util.spec_from_file_location(path.stem, path)
        if module_spec is None or module_spec.loader is None:
            raise SystemExit(f"cannot load {path}")
        module = importlib.util.module_from_spec(module_spec)
        sys.path.insert(0, str(path.parent))
        module_spec.loader.exec_module(module)
    else:
        module = importlib.import_module(target)
    strategy = getattr(module, attr)()
    for needed in ("name", "universe", "target_weights"):
        if not hasattr(strategy, needed):
            raise SystemExit(f"{spec} has no `{needed}`: see foundry_exec.strategy.Strategy")
    return strategy


def load_limits(path: str | None) -> RiskLimits:
    if not path:
        return RiskLimits()
    raw: dict[str, Any] = json.loads(Path(path).read_text())
    if "max_quote_age_minutes" in raw:
        raw["max_quote_age"] = timedelta(minutes=float(raw.pop("max_quote_age_minutes")))
    return RiskLimits(**raw)


def _alpaca():  # type: ignore[no-untyped-def]
    from foundry_exec.brokers.alpaca import AlpacaPaperBroker

    return AlpacaPaperBroker.from_env()


class _NoStrategy:
    name = "reconcile-only"
    universe: tuple[str, ...] = ()

    def target_weights(self, ctx: object) -> dict[str, float]:
        return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="foundry-exec", description="Run your strategy through a fail-closed execution layer."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="offline multi-day demo with a paper simulator")
    sub.add_parser("check", help="read-only Alpaca paper connectivity check")
    for name in ("init", "run", "reconcile", "status", "resume"):
        p = sub.add_parser(name)
        p.add_argument("--state", required=True, help="state folder (ledger, claims, halts)")
        if name == "run":
            p.add_argument("--strategy", required=True, help="file.py:Class or module:Class")
            p.add_argument("--data", help="CSV of date,symbol,close for ctx.history()")
            p.add_argument("--limits", help="JSON of RiskLimits overrides")
            p.add_argument("--dry-run", action="store_true", help="plan and price, send nothing")
        if name == "resume":
            p.add_argument("--by", required=True)
            p.add_argument("--reason", required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "demo":
            from foundry_exec.demo import main as demo

            demo()
            return 0
        if args.command == "check":
            broker = _alpaca()
            from datetime import UTC, datetime

            from foundry_exec.core.recon import ET

            snap = broker.snapshot(datetime.now(UTC).astimezone(ET).date())
            print(f"account {broker.account_id}: cash {snap.cash:,.2f}, "
                  f"{len(snap.positions)} positions, {len(snap.orders)} orders today")  # fmt: skip
            print("quotes:", {s: (q.bid, q.ask) for s, q in broker.quotes(["SPY"]).items()})
            return 0

        store = StateStore(args.state)
        if args.command == "status":
            halt = store.halt_state()
            print(f"account {store.account()}  status {halt.status.value}  since {halt.since}"
                  f"  by {halt.actor}\n  {halt.reason}")  # fmt: skip
            for at, kind, detail in store.events(15):
                print(f"{at[:19]}  {kind:18} {json.dumps(detail)[:160]}")
            return 0
        if args.command == "resume":
            store.resume(by=args.by, reason=args.reason)
            print("resumed: ACTIVE")
            return 0

        broker = _alpaca()
        if args.command == "init":
            Engine(_NoStrategy(), broker, store).initialise()
            print(f"initialised {args.state} on account {broker.account_id}")
            return 0
        if args.command == "reconcile":
            verdict = Engine(_NoStrategy(), broker, store).reconcile("manual_reconcile")
            print(f"verdict {verdict.value}")
            return 0 if verdict.value == "clean" else 2
        if args.command == "run":
            engine = Engine(
                load_strategy(args.strategy), broker, store,
                data=load_csv(args.data) if args.data else InMemoryMarketData({}),
                limits=load_limits(args.limits),
            )  # fmt: skip
            report = engine.run_session(dry_run=args.dry_run)
            print(report.summary())
            return 2 if report.status == "halted" else 0
    except (BrokerError, StateError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

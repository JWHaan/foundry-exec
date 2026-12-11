"""``foundry-exec``: run a strategy through the fail-closed execution layer. Paper only.

    foundry-exec demo [--keep DIR]        one simulated week, offline, no keys
    foundry-exec init                     write foundry-exec.toml + my_strategy.py, adopt baseline
    foundry-exec check                    validate the config and reach the broker (read only)
    foundry-exec preflight                engine readiness, read only
    foundry-exec run [--dry-run]          one trading session
    foundry-exec reconcile [--end-of-day] reconcile ledger against broker now
    foundry-exec status [--events N]      halt state and recent audit events
    foundry-exec resume --by NAME --reason TEXT    a human clears a halt

Every command except ``demo`` reads ``--config`` (default ``./foundry-exec.toml``).
``status`` and ``resume`` only need the state folder, so ``--state DIR`` works without a
config file. Only ``init`` creates a state folder; every other command refuses one that
does not exist yet, and writes nothing there.

Exit codes (stable; use them in cron jobs and CI):

====  =====================================================================
0     OK: the command did what it says (a session with nothing to trade
      or on a holiday is OK)
1     error: bad config, unreachable broker, state missing or bound to
      another account, or an invariant check failed in ``demo``
2     usage error (bad command line), from argparse
3     halted: the engine is SUSPENDED or KILLED, whether this command halted
      it or it already was (``check``, ``preflight``, ``run``, ``reconcile``
      and ``status`` all report it)
4     degraded: the command ran but could not do its job normally, e.g. a
      failed preflight check, a strategy error, a reviewer that failed (its
      conservative fallback applied), a send whose outcome is UNCERTAIN, a
      post-trade reconcile that could not run, a run skipped because another
      run holds the state folder's lock, or a session that placed no orders
      because a read failed, a quote was stale or an outcome is uncertain
====  =====================================================================
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import date
from pathlib import Path

from foundry_exec import __version__
from foundry_exec.config import (
    DEFAULT_CONFIG,
    STARTER_CONFIG,
    STARTER_STRATEGY,
    Config,
    ConfigError,
    build_broker,
    load_config,
    load_data,
    load_reviewers,
    load_strategy,
    persist_broker,
    refresh_simulated,
)
from foundry_exec.core.audit_log import format_events
from foundry_exec.core.broker import Broker, BrokerError
from foundry_exec.core.calendar import us_equities
from foundry_exec.core.engine import (
    LOCK_HELD,
    Check,
    Engine,
    PreflightReport,
    SessionReport,
    open_state_folder,
)
from foundry_exec.core.recon import Verdict
from foundry_exec.core.simulated import SimulatedBroker
from foundry_exec.core.store import EngineState, EngineStatus, StateError
from foundry_exec.core.strategy import Strategy, StrategyContext
from foundry_exec.core.types import (
    BrokerSnapshot,
    Clock,
    PricedOrder,
    SubmitResult,
    SubmitStatus,
    system_clock,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_HALTED = 3
EXIT_DEGRADED = 4

#: ``SessionReport`` reasons that mean "fine, just nothing to do".
_BENIGN_NO_ORDERS = ("nothing to trade",)
#: Review notes the engine writes when a reviewer chunk failed and fell back.
_REVIEW_FALLBACK = ("judge chunk", "audit chunk")
#: The guard note the engine writes when the post-trade reconcile could not run.
_POST_TRADE_UNAVAILABLE = "post-trade unavailable"


class _NoStrategy:
    """Stands in where a command needs no strategy (init, reconcile)."""

    name = "reconcile-only"
    universe: tuple[str, ...] = ()

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]:
        return {}


# ------------------------------------------------------------------------ helpers


def _say(text: str = "") -> None:
    print(text)


def _warn(text: str) -> None:
    print(text, file=sys.stderr)


def _config(args: argparse.Namespace) -> Config:
    config = load_config(args.config)
    if getattr(args, "state", None):
        config = replace(config, state=Path(args.state).resolve())
    return config


def _require_state(folder: Path) -> None:
    """Refuse a state folder ``init`` has not created, before anything is written."""

    if not folder.is_dir():
        raise StateError(f"no engine state in {folder} (run `foundry-exec init` first)")
    missing = [name for name in ("state.sqlite", "claims.sqlite") if not (folder / name).is_file()]
    if missing:
        raise StateError(
            f"no engine state in {folder}: missing {', '.join(missing)} "
            "(run `foundry-exec init` first)"
        )


def _state_only(args: argparse.Namespace, *, read_only: bool = False) -> EngineState:
    """The engine state for ``status``/``resume``: from ``--state`` or the config."""

    folder = Path(args.state) if args.state else _config(args).state
    _require_state(folder)
    return EngineState(folder / "state.sqlite", read_only=read_only)


def command_clock(config: Config) -> Clock:
    """The clock for one command.

    Real paper brokers use the wall clock. The simulated broker shares the engine's
    clock, so one command runs at one frozen instant: every quote, order and audit
    record it writes carries the same timestamp, which keeps simulated runs easy to
    read and compare.
    """

    if config.broker != "simulated":
        return system_clock
    frozen = system_clock()
    return lambda: frozen


def _engine(
    config: Config,
    broker: Broker,
    strategy: Strategy | None = None,
    *,
    clock: Clock = system_clock,
    reviewers: bool = False,
) -> Engine:
    _require_state(config.state)
    claims, state = open_state_folder(config.state, clock=clock)
    judge, auditor = load_reviewers(config) if reviewers else (None, None)
    return Engine(
        strategy or _NoStrategy(),
        broker,
        claims,
        state,
        data=load_data(config) if strategy is not None else None,
        limits=config.limits,
        judge=judge,
        auditor=auditor,
        review_timeout=config.review_timeout,
        clock=clock,
    )


def _halted(state: EngineState) -> bool:
    return state.halt_state().status is not EngineStatus.ACTIVE


def session_exit_code(report: SessionReport, state: EngineState) -> int:
    """Map one session's outcome to an exit code (see the module docstring)."""

    if report.status == "failed":
        return EXIT_ERROR
    if any(
        o.reason.startswith(("claim failed", "send check failed", "claim result write failed"))
        for o in report.outcomes.values()
    ):
        return EXIT_ERROR
    if report.status == "halted" or _halted(state):
        return EXIT_HALTED
    if report.status == "strategy_error":
        return EXIT_DEGRADED
    if report.status == "skipped" and report.reason == LOCK_HELD:
        return EXIT_DEGRADED  # another run holds the lock: this one did nothing
    if any(o.reason == "outside regular trading hours" for o in report.outcomes.values()):
        return EXIT_DEGRADED
    if any(g.startswith(_POST_TRADE_UNAVAILABLE) for g in report.guard):
        return EXIT_DEGRADED  # nothing confirmed what the sends did
    if any(
        o.result is not None and o.result.status is SubmitStatus.UNCERTAIN
        for o in report.outcomes.values()
    ):
        return EXIT_DEGRADED  # a reply was lost; reconciliation decides
    if any(note.startswith(_REVIEW_FALLBACK) for note in report.review):
        return EXIT_DEGRADED  # a reviewer failed and its conservative fallback applied
    if report.status == "no_orders" and not report.reason.startswith(_BENIGN_NO_ORDERS):
        return EXIT_DEGRADED
    if (
        report.status == "dry_run"
        and report.reason
        and not report.reason.startswith(_BENIGN_NO_ORDERS)
    ):
        return EXIT_DEGRADED
    return EXIT_OK


# ----------------------------------------------------------------------- commands


def cmd_demo(args: argparse.Namespace) -> int:
    from foundry_exec.demo import main as demo

    try:
        demo(keep=args.keep)
    except AssertionError as exc:
        _warn(f"demo invariant failed: {exc}")
        return EXIT_ERROR
    if args.keep:
        _say(f"\nstate kept in {args.keep}: try `foundry-exec status --state {args.keep}`")
    return EXIT_OK


def cmd_init(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    folder = config_path.parent
    folder.mkdir(parents=True, exist_ok=True)
    if config_path.exists():
        _say(f"{config_path} exists; left unchanged")
    else:
        config_path.write_text(STARTER_CONFIG, encoding="utf-8")
        _say(f"wrote {config_path}")
        strategy_path = folder / "my_strategy.py"
        if strategy_path.exists():
            _say(f"{strategy_path} exists; left unchanged")
        else:
            strategy_path.write_text(STARTER_STRATEGY, encoding="utf-8")
            _say(f"wrote {strategy_path}")
    config = _config(args)
    clock = command_clock(config)
    claims, state = open_state_folder(config.state, clock=clock)
    if state.initialised():
        _say(f"state {config.state} already initialised for account {state.account_id()}")
        return EXIT_OK
    broker = build_broker(config, clock)
    Engine(_NoStrategy(), broker, claims, state, clock=clock).initialise()
    persist_broker(config, broker)
    _say(
        f"adopted account {broker.account_id} ({config.broker}) as the ledger baseline "
        f"in {config.state}"
    )
    _say("next: foundry-exec check && foundry-exec run --dry-run")
    return EXIT_OK


def cmd_check(args: argparse.Namespace) -> int:
    config = _config(args)
    _say(f"config {config.path}: broker {config.broker}, state {config.state}")
    strategy = load_strategy(config.strategy, config.base) if config.strategy else None
    if strategy is not None:
        _say(f"strategy {strategy.name}: universe {', '.join(strategy.universe) or '(empty)'}")
    else:
        _say("strategy: none configured (run needs one)")
    judge, auditor = load_reviewers(config)
    _say(f"reviewers: judge {'yes' if judge else 'no'}, auditor {'yes' if auditor else 'no'}")
    load_data(config)
    clock = command_clock(config)
    broker = build_broker(config, clock)
    session = us_equities().session_for(clock())
    snap = broker.snapshot(session)
    _say(
        f"broker account {broker.account_id}: cash {snap.cash:,.2f}, "
        f"{len(snap.positions)} positions, {len(snap.orders)} orders on {session.isoformat()}"
    )
    symbols = sorted(set(strategy.universe if strategy else ()) | snap.held_symbols())
    quotes = broker.quotes(symbols) if symbols else {}
    _say(f"quotes: {len(quotes)}/{len(symbols)} symbols answered")
    state_missing = False
    try:
        _require_state(config.state)
        state = EngineState(config.state / "state.sqlite", read_only=True)
        bound = state.account_id()
        halt = state.halt_state()
    except StateError:
        state_missing = True
        _say(f"engine state {config.state}: not initialised (run `foundry-exec init`)")
    else:
        if bound != broker.account_id:
            _warn(
                f"error: state in {config.state} belongs to account {bound}, "
                f"broker is {broker.account_id}"
            )
            return EXIT_ERROR
        _say(
            f"engine state {config.state}: {halt.status.value}"
            + (
                f" ({halt.reason})"
                if halt.reason and halt.status is not EngineStatus.ACTIVE
                else ""
            )
        )
        if halt.status is not EngineStatus.ACTIVE:
            _say(
                "action: inspect with `foundry-exec status` and clear with "
                "`foundry-exec resume --by NAME --reason TEXT`"
            )
            return EXIT_HALTED
    if state_missing or not config.strategy:
        return EXIT_DEGRADED
    return EXIT_OK


def _preflight_actions(report: PreflightReport) -> list[str]:
    hints: list[str] = []
    for check in report.checks:
        if check.ok:
            continue
        if check.name == "strategy":
            hints.append('set `strategy = "file.py:Class"` in your config before running')
        elif check.name == "account":
            hints.append("verify the state folder matches the configured broker account")
        elif check.name == "halt":
            hints.append(
                "inspect with `foundry-exec status` and clear with "
                "`foundry-exec resume --by NAME --reason TEXT`"
            )
        elif check.name == "session":
            hints.append("wait for regular US market hours (09:30-16:00 ET, trading days)")
        elif check.name == "broker":
            hints.append("check broker credentials, connectivity, and account status")
        elif check.name == "reconcile":
            hints.append(
                "resolve the broker/ledger break (run `foundry-exec reconcile` to record/inspect)"
            )
        elif check.name == "quotes":
            hints.append("verify market data feed and quote freshness for the strategy universe")
    return hints


def cmd_preflight(args: argparse.Namespace) -> int:
    config = _config(args)
    strategy = load_strategy(config.strategy, config.base) if config.strategy else None
    clock = command_clock(config)
    engine = _engine(config, build_broker(config, clock), strategy, clock=clock)
    report = engine.preflight()
    if strategy is None:
        report = PreflightReport(
            (
                *report.checks,
                Check(
                    "strategy",
                    False,
                    'none configured (set `strategy = "file.py:Class"` in config)',
                ),
            )
        )
    _say(report.summary())
    if not report.ok:
        for hint in _preflight_actions(report):
            _say(f"  action: {hint}")
        failed = {c.name for c in report.checks if not c.ok}
        if "halt" in failed:
            return EXIT_HALTED
        if failed & {"account", "broker"}:
            return EXIT_ERROR
        return EXIT_DEGRADED
    return EXIT_OK


def _sync_simulated_for_run(config: Config, broker: SimulatedBroker) -> None:
    """Keep a CLI-managed simulated broker synchronised inside the engine's run lock."""

    refreshed = False
    orig_snapshot = broker.snapshot
    orig_place = broker.place

    def synced_snapshot(session: date) -> BrokerSnapshot:
        nonlocal refreshed
        if not refreshed:
            refresh_simulated(config, broker)
            refreshed = True
        return orig_snapshot(session)

    def synced_place(order: PricedOrder) -> SubmitResult:
        result = orig_place(order)
        persist_broker(config, broker)
        return result

    broker.snapshot = synced_snapshot  # type: ignore[method-assign]
    broker.place = synced_place  # type: ignore[method-assign]


def cmd_run(args: argparse.Namespace) -> int:
    config = _config(args)
    if not config.strategy:
        raise ConfigError('set `strategy = "file.py:Class"` in the config to run')
    strategy = load_strategy(config.strategy, config.base)
    clock = command_clock(config)
    broker = build_broker(config, clock)
    if not args.dry_run and isinstance(broker, SimulatedBroker):
        _sync_simulated_for_run(config, broker)
    engine = _engine(config, broker, strategy, clock=clock, reviewers=True)
    report = engine.run_session(dry_run=args.dry_run)
    if not args.dry_run and report.status != "skipped":
        persist_broker(config, broker)
    _say(report.summary())
    code = session_exit_code(report, engine.state)
    if code == EXIT_HALTED:
        _say(
            "  state: HALTED (inspect with `foundry-exec status`; "
            "clear with `foundry-exec resume --by NAME --reason TEXT`)"
        )
    elif code == EXIT_ERROR:
        _warn(f"fatal: {report.reason or report.status}")
    elif code == EXIT_DEGRADED:
        detail = report.reason or "; ".join(report.review) or "; ".join(report.guard)
        _say(f"  state: DEGRADED ({detail})" if detail else "  state: DEGRADED")
    return code


def cmd_reconcile(args: argparse.Namespace) -> int:
    config = _config(args)
    clock = command_clock(config)
    broker = build_broker(config, clock)
    engine = _engine(config, broker, clock=clock)
    verdict = engine.end_of_day() if args.end_of_day else engine.reconcile("manual_reconcile")
    label = "end_of_day" if args.end_of_day else "manual_reconcile"
    recorded = [e for e in engine.state.events(10) if e.kind == label]
    _say(str(recorded[-1].detail.get("detail", "")) if recorded else f"verdict {verdict.value}")
    halt = engine.state.halt_state()
    if verdict is not Verdict.CLEAN or halt.status is not EngineStatus.ACTIVE:
        if verdict is Verdict.CLEAN:
            _say(f"engine is still {halt.status.value}: a human must resume it")
        return EXIT_HALTED
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    state = _state_only(args, read_only=True)
    halt = state.halt_state()
    _say(
        f"account {state.account_id()}  status {halt.status.value}  since "
        f"{halt.since.isoformat()}  by {halt.actor}"
    )
    if halt.reason:
        _say(f"  {halt.reason}")
    _say(format_events(state.events(args.events)))
    return EXIT_HALTED if halt.status is not EngineStatus.ACTIVE else EXIT_OK


def cmd_resume(args: argparse.Namespace) -> int:
    state = _state_only(args, read_only=False)
    previous = state.halt_state().status
    state.resume(by=args.by, reason=args.reason)
    _say(f"resumed by {args.by.strip()}: {previous.value} -> ACTIVE")
    return EXIT_OK


COMMANDS = {
    "demo": cmd_demo,
    "init": cmd_init,
    "check": cmd_check,
    "preflight": cmd_preflight,
    "run": cmd_run,
    "reconcile": cmd_reconcile,
    "status": cmd_status,
    "resume": cmd_resume,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="foundry-exec",
        description="Run a strategy through a fail-closed execution layer (paper trading only).",
        epilog="exit codes: 0 ok, 1 error, 2 usage, 3 halted, 4 degraded",
    )
    parser.add_argument("--version", action="version", version=f"foundry-exec {__version__}")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--config", default=DEFAULT_CONFIG, help=f"TOML config file (default {DEFAULT_CONFIG})"
    )
    common.add_argument("--state", help="state folder; overrides the config's `state`")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    demo = sub.add_parser("demo", help="one simulated week, offline, no keys")
    demo.add_argument("--keep", metavar="DIR", help="keep the demo's state in DIR")
    sub.add_parser(
        "init", parents=[common], help="write a starter config and strategy; adopt a baseline"
    )
    sub.add_parser("check", parents=[common], help="validate config and reach the broker")
    sub.add_parser("preflight", parents=[common], help="engine readiness, read only")
    run = sub.add_parser("run", parents=[common], help="run one trading session")
    run.add_argument("--dry-run", action="store_true", help="plan and price; send nothing")
    reconcile = sub.add_parser("reconcile", parents=[common], help="reconcile now")
    reconcile.add_argument(
        "--end-of-day", action="store_true", help="record it as the end-of-day reconcile"
    )
    status = sub.add_parser("status", parents=[common], help="halt state and recent events")
    status.add_argument("--events", type=int, default=20, help="how many events (default 20)")
    resume = sub.add_parser("resume", parents=[common], help="a named human clears a halt")
    resume.add_argument("--by", required=True, help="your name")
    resume.add_argument("--reason", required=True, help="what you checked")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return COMMANDS[args.command](args)
    except (ConfigError, BrokerError, StateError) as exc:
        _warn(f"error: {exc}")
        return EXIT_ERROR
    except Exception as exc:  # anything else is still an error exit, not a traceback
        _warn(f"error: {type(exc).__name__}: {exc}")
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())

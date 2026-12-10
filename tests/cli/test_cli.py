"""The ``foundry-exec`` command line against the simulated broker and fakes. Offline."""

from __future__ import annotations

import json
import textwrap
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from foundry_exec import cli
from foundry_exec.cli import (
    EXIT_DEGRADED,
    EXIT_ERROR,
    EXIT_HALTED,
    EXIT_OK,
    main,
    session_exit_code,
)
from foundry_exec.config import (
    ConfigError,
    build_broker,
    load_config,
    load_simulated,
    parse_config,
    parse_limits,
    save_simulated,
)
from foundry_exec.core.calendar import ET
from foundry_exec.core.engine import LOCK_HELD, SessionReport, open_state_folder
from foundry_exec.core.gate import SendOutcome
from foundry_exec.core.simulated import SimulatedBroker
from foundry_exec.core.types import OrderState, SubmitResult, SubmitStatus

MON = date(2026, 12, 7)


def at(day: date, hour: int = 10) -> datetime:
    return datetime.combine(day, time(hour, 0), ET)


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """Pin the CLI's wall clock (a list so tests can move it)."""

    current = [at(MON)]
    monkeypatch.setattr(cli, "system_clock", lambda: current[0])
    return current


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: list[datetime]) -> Path:
    """A folder with ``foundry-exec init`` already run; cwd is that folder."""

    monkeypatch.chdir(tmp_path)
    assert main(["init"]) == EXIT_OK
    return tmp_path


def config_args(project: Path) -> list[str]:
    return ["--config", str(project / "foundry-exec.toml")]


def edit_config(project: Path, old: str, new: str) -> None:
    path = project / "foundry-exec.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


# --------------------------------------------------------------------------- init


def test_init_writes_starter_files_and_adopts_the_baseline(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (project / "foundry-exec.toml").is_file()
    assert (project / "my_strategy.py").is_file()
    config = load_config(project / "foundry-exec.toml")
    assert config.broker == "simulated" and config.state == project / "foundry-state"
    assert (config.state / "state.sqlite").is_file()
    assert (config.state / "simulated_broker.json").is_file()
    capsys.readouterr()
    (project / "my_strategy.py").write_text("# mine")
    assert main(["init"]) == EXIT_OK  # idempotent: nothing overwritten
    out = capsys.readouterr().out
    assert "left unchanged" in out and "already initialised" in out
    assert (project / "my_strategy.py").read_text() == "# mine"


def test_check_and_preflight_pass_on_a_fresh_project(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["check"]) == EXIT_OK
    assert "quotes: 3/3" in capsys.readouterr().out
    assert main(["preflight"]) == EXIT_OK
    assert "preflight: OK" in capsys.readouterr().out


# ---------------------------------------------------------------------------- run


def test_run_trades_then_has_nothing_to_do_and_state_survives_processes(
    project: Path,
    now: list[datetime],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["run", "--dry-run"]) == EXIT_OK
    assert "dry_run" in capsys.readouterr().out
    claims, _ = open_state_folder(project / "foundry-state")
    assert claims.claims() == []  # a dry run claims nothing
    assert main(["run"]) == EXIT_OK
    assert "traded" in capsys.readouterr().out
    now[0] += timedelta(minutes=5)
    assert main(["run"]) == EXIT_OK  # the simulated account was saved and reloaded
    assert "nothing to trade" in capsys.readouterr().out
    assert main(["reconcile"]) == EXIT_OK
    now[0] = at(MON, 17)
    assert main(["reconcile", "--end-of-day"]) == EXIT_OK
    _, state = open_state_folder(project / "foundry-state")
    assert {"post_trade", "manual_reconcile", "end_of_day"} <= {e.kind for e in state.events()}


def test_rogue_order_halts_and_only_resume_clears_it(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = load_config(project / "foundry-exec.toml")
    broker = load_simulated(config, lambda: at(MON))
    broker.rogue_order("MSFT", 5)
    save_simulated(config, broker)
    assert main(["run"]) == EXIT_HALTED
    assert main(["status"]) == EXIT_HALTED
    assert main(["preflight"]) == EXIT_HALTED
    assert main(["run"]) == EXIT_HALTED  # automation never clears it
    capsys.readouterr()
    assert main(["resume", "--by", "operator", "--reason", "checked the broker"]) == EXIT_OK
    assert "KILLED -> ACTIVE" in capsys.readouterr().out
    assert main(["status", "--state", str(project / "foundry-state")]) == EXIT_OK


def test_strategy_error_is_degraded_not_halted(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (project / "my_strategy.py").write_text(
        textwrap.dedent("""
        class MyStrategy:
            name = "broken"
            universe = ("AAPL",)
            def target_weights(self, ctx):
                raise RuntimeError("bug")
        """)
    )
    assert main(["run"]) == EXIT_DEGRADED
    assert "strategy_error" in capsys.readouterr().out
    assert main(["status"]) == EXIT_OK


def test_weekend_session_is_skipped_ok(
    project: Path, now: list[datetime], capsys: pytest.CaptureFixture[str]
) -> None:
    now[0] = at(MON - timedelta(days=1))
    assert main(["run"]) == EXIT_OK
    assert "not a trading day" in capsys.readouterr().out


def test_reviewers_from_config_are_applied(project: Path) -> None:
    (project / "my_reviewers.py").write_text(
        textwrap.dedent("""
        from foundry_exec import JudgeDecision

        def judge(ctx):
            return JudgeDecision(vetoes=frozenset({"MSFT"}))

        def auditor(ctx):
            raise RuntimeError("model unavailable")
        """)
    )
    path = project / "foundry-exec.toml"
    path.write_text(
        path.read_text()
        + '\n[review]\njudge = "my_reviewers:judge"\nauditor = "my_reviewers:auditor"\n'
    )
    # The auditor fails, so every order is rejected: nothing trades, which is degraded.
    assert main(["run"]) == EXIT_DEGRADED
    broker = load_simulated(load_config(path), lambda: at(MON))
    assert broker.place_calls == []
    _, state = open_state_folder(project / "foundry-state")
    plan = [e for e in state.events() if e.kind == "plan"][-1]
    assert plan.detail["vetoes"] == ["MSFT"]
    assert any("audit chunk" in note for note in plan.detail["review"])


# ------------------------------------------------------------------ errors and exits


def test_missing_config_is_an_error_not_a_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["run"]) == EXIT_ERROR
    assert "foundry-exec init" in capsys.readouterr().err
    assert main(["status", "--state", str(tmp_path / "nothing")]) == EXIT_ERROR


def test_usage_errors_exit_2() -> None:
    with pytest.raises(SystemExit) as raised:
        main(["resume"])  # --by and --reason are required
    assert raised.value.code == 2


def test_alpaca_without_keys_fails_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    config = tmp_path / "alpaca.toml"
    config.write_text('[broker]\nkind = "alpaca"\n')
    assert main(["init", "--config", str(config)]) == EXIT_ERROR
    assert "APCA_API_KEY_ID" in capsys.readouterr().err


def test_moomoo_is_selected_by_config(
    tmp_path: Path, now: list[datetime], capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "my_mcp.py").write_text(
        textwrap.dedent("""
        from datetime import datetime, time
        from foundry_exec import ET, Quote
        from tests.fakes.fake_moomoo import FakeMoomoo

        NOW = datetime(2026, 12, 7, 10, 0, tzinfo=ET)
        call_tool = FakeMoomoo(acc_id="m-1", clock=lambda: NOW, cash=100_000.0,
                               quotes={"AAA": (49.98, 50.02)})

        def quotes(symbols):
            return {s: Quote(s, *call_tool.quotes[s], NOW) for s in symbols
                    if s in call_tool.quotes}
        """)
    )
    config = tmp_path / "moomoo.toml"
    config.write_text(
        textwrap.dedent("""
        [broker]
        kind = "moomoo"
        [broker.moomoo]
        acc_id = "m-1"
        call_tool = "my_mcp:call_tool"
        quote_source = "my_mcp:quotes"
        """)
    )
    assert main(["check", "--config", str(config)]) == EXIT_DEGRADED  # no strategy set
    assert "broker account m-1" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ("stratgy = 'x.py:X'", "unknown keys: stratgy"),
        ("[broker]\nkind = 'ibkr'", "broker.kind must be one of"),
        ("[broker]\nkind = 'alpaca'\n[broker.alpaca]\nsecret_key = 'x'", "must not hold"),
        ("[broker]\nkind = 'moomoo'\n[broker.moomoo]\nacc_id = '1'", "needs call_tool"),
        # Tables for brokers that are not selected are checked too.
        ("[broker.alpaca]\napi_secret_key = 'PKSECRET'", "must not hold credentials"),
        ("[broker.moomoo]\nacc_idd = '1'", "broker.moomoo] has unknown keys: acc_idd"),
        ("[broker]\nkind = 'alpaca'\n[broker.simulated]\ncash = 1\ntoken = 'x'", "must not"),
        # The Moomoo market is pinned to US paper (100), not a setting.
        (
            "[broker]\nkind = 'moomoo'\n[broker.moomoo]\nacc_id = '1'\n"
            "call_tool = 'm:c'\nmarket = 1",
            "market is not configurable",
        ),
        ("[limits]\nmax_position_weight = 0.9", "[limits]"),
        ("[limits]\nmax_quote_age_minutes = 60", "max_quote_age"),
        ("[review]\ntimeout_seconds = 0", "timeout_seconds"),
    ],
)
def test_config_is_strict(tmp_path: Path, toml: str, message: str) -> None:
    path = tmp_path / "c.toml"
    path.write_text(toml)
    with pytest.raises(ConfigError, match=message.replace("[", r"\[")):
        load_config(path)


def test_limits_and_paths_are_parsed(tmp_path: Path) -> None:
    limits = parse_limits({"max_quote_age_minutes": 2, "max_order_notional": 5000.0})
    assert limits.max_quote_age == timedelta(minutes=2) and limits.max_order_notional == 5000.0
    config = parse_config({"state": "s", "data": "d.csv"}, tmp_path / "x.toml")
    assert config.state == (tmp_path / "s").resolve() and config.data == (tmp_path / "d.csv")


def test_session_exit_codes(tmp_path: Path) -> None:
    _, state = open_state_folder(tmp_path)
    state.initialise(SimulatedBroker(clock=lambda: at(MON)).snapshot(MON))
    report = SessionReport(MON, "traded")
    assert session_exit_code(report, state) == EXIT_OK
    assert session_exit_code(SessionReport(MON, "no_orders", "nothing to trade"), state) == 0
    degraded = SessionReport(MON, "no_orders", "broker unavailable: down")
    assert session_exit_code(degraded, state) == EXIT_DEGRADED
    assert session_exit_code(SessionReport(MON, "strategy_error"), state) == EXIT_DEGRADED
    assert session_exit_code(SessionReport(MON, "halted"), state) == EXIT_HALTED
    fallback = SessionReport(MON, "traded", review=["audit chunk 2/2: TimeoutError: slow"])
    assert session_exit_code(fallback, state) == EXIT_DEGRADED


def test_session_exit_code_flags_uncertain_sends_and_missing_post_trade(tmp_path: Path) -> None:
    _, state = open_state_folder(tmp_path)
    state.initialise(SimulatedBroker(clock=lambda: at(MON)).snapshot(MON))
    sent = SendOutcome("intent_a", "AAA", True, SubmitResult(SubmitStatus.SUBMITTED, "o-1"))
    lost = SendOutcome("intent_b", "BBB", True, SubmitResult(SubmitStatus.UNCERTAIN, None))
    clean = ["pre-trade clean", "post-trade clean"]
    assert (
        session_exit_code(SessionReport(MON, "traded", outcomes={"a": sent}, guard=clean), state)
        == 0
    )
    uncertain = SessionReport(MON, "traded", outcomes={"a": sent, "b": lost}, guard=clean)
    assert session_exit_code(uncertain, state) == EXIT_DEGRADED
    unread = ["pre-trade clean", "post-trade unavailable (the next pre-trade reconcile decides)"]
    no_post = SessionReport(MON, "traded", outcomes={"a": sent}, guard=unread)
    assert session_exit_code(no_post, state) == EXIT_DEGRADED
    # A run skipped because another run holds the state folder's lock did nothing.
    assert session_exit_code(SessionReport(MON, "skipped", LOCK_HELD), state) == EXIT_DEGRADED
    assert session_exit_code(SessionReport(MON, "skipped", "not a trading day"), state) == 0


def test_reconcile_and_check_exit_3_while_halted_even_once_clean(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sim_file = project / "foundry-state" / "simulated_broker.json"
    saved = sim_file.read_text()
    edited = json.loads(saved)
    edited["cash"] = "99000"
    sim_file.write_text(json.dumps(edited))
    assert main(["reconcile"]) == EXIT_HALTED  # the break suspends
    sim_file.write_text(saved)  # the cause is gone, the halt is not
    assert main(["reconcile"]) == EXIT_HALTED
    assert "a human must resume it" in capsys.readouterr().out
    assert main(["reconcile", "--end-of-day"]) == EXIT_HALTED
    assert main(["check"]) == EXIT_HALTED
    assert main(["status"]) == EXIT_HALTED
    assert main(["resume", "--by", "operator", "--reason", "cash restored"]) == EXIT_OK
    assert main(["reconcile"]) == EXIT_OK
    assert main(["check"]) == EXIT_OK


@pytest.mark.parametrize("command", ["preflight", "run", "reconcile"])
def test_commands_other_than_init_never_create_state(
    project: Path, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fresh = project / "fresh"
    assert main([command, "--state", str(fresh)]) == EXIT_ERROR
    assert "run `foundry-exec init` first" in capsys.readouterr().err
    assert not fresh.exists() or list(fresh.iterdir()) == []
    assert main(["status", "--state", str(fresh)]) == EXIT_ERROR  # still nothing there


# ------------------------------------------------------------- simulated persistence


def test_simulated_broker_round_trips_and_expires_old_day_orders(tmp_path: Path) -> None:
    path = tmp_path / "c.toml"
    path.write_text("[broker.simulated]\nprices = { AAA = 50.0 }\nfee_per_order = '0.99'\n")
    config = load_config(path)
    broker = load_simulated(config, lambda: at(MON))
    broker.hold("AAA")
    broker.rogue_order("AAA", 3)
    broker.cash -= Decimal("1.23")
    save_simulated(config, broker)

    same_day = build_broker(config, lambda: at(MON))
    assert isinstance(same_day, SimulatedBroker)
    assert same_day.cash == broker.cash and len(same_day.orders) == 1
    assert same_day.snapshot(MON).orders[0].state is OrderState.WORKING

    next_day = load_simulated(config, lambda: at(MON + timedelta(days=1)))
    assert next_day.snapshot(MON).orders[0].state is OrderState.CANCELLED  # day order expired
    other = tmp_path / "o.toml"
    other.write_text(f"state = '{config.state}'\n[broker.simulated]\naccount_id = 'other'\n")
    with pytest.raises(ConfigError, match="use a new state folder"):
        load_simulated(load_config(other), lambda: at(MON))

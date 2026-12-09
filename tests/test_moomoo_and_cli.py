"""The Moomoo broker behind the generic interface, and the CLI."""

from __future__ import annotations

import textwrap
from datetime import date, datetime, time, timedelta
from pathlib import Path

from examples.fake_moomoo import FakeMoomoo

from foundry_exec import Engine, StateStore
from foundry_exec.brokers.moomoo import MoomooBroker
from foundry_exec.cli import load_strategy, main
from foundry_exec.core.gate import Quote
from foundry_exec.core.moomoo_adapter import MoomooPaperAdapter
from foundry_exec.core.recon import ET

DAY = date(2026, 12, 7)


def test_engine_trades_moomoo_through_the_generic_interface(tmp_path: Path) -> None:
    clock_now = [datetime.combine(DAY, time(10, 0), ET)]
    clock = lambda: clock_now[0]  # noqa: E731
    fake = FakeMoomoo(acc_id="m-1", clock=clock, cash=100_000.0,
                      quotes={"AAA": (49.98, 50.02), "BBB": (119.95, 120.05)})  # fmt: skip

    def quotes(symbols):  # type: ignore[no-untyped-def]
        return {s: Quote(*fake.quotes[s], clock()) for s in symbols if s in fake.quotes}

    broker = MoomooBroker(MoomooPaperAdapter(fake, acc_id="m-1", clock=clock), quotes)

    class TwoNames:
        name = "two"
        universe = ("AAA", "BBB")

        def target_weights(self, ctx):  # type: ignore[no-untyped-def]
            return {"AAA": 0.04, "BBB": 0.04}

    engine = Engine(TwoNames(), broker, StateStore(tmp_path / "s"), clock=clock)
    engine.initialise()
    report = engine.run_session()
    assert report.status == "traded"
    assert report.guard == ["pre-trade clean", "post-trade clean"]  # fees explained
    clock_now[0] += timedelta(days=1)
    assert engine.reconcile().value == "clean"


def test_load_strategy_from_a_file(tmp_path: Path) -> None:
    path = tmp_path / "my_strategy.py"
    path.write_text(textwrap.dedent('''
        class Mine:
            name = "mine"
            universe = ("AAA",)
            def target_weights(self, ctx):
                return {"AAA": 0.02}
    '''))
    strategy = load_strategy(f"{path}:Mine")
    assert strategy.name == "mine"
    assert load_strategy("foundry_exec.examples:SmaTrend").name == "sma-trend"


def test_cli_demo_status_and_resume(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    assert main(["demo"]) == 0
    assert "invariants hold" in capsys.readouterr().out
    from foundry_exec.demo import run

    run(tmp_path / "state", quiet=True)
    assert main(["status", "--state", str(tmp_path / "state")]) == 0
    out = capsys.readouterr().out
    assert "ACTIVE" in out and "resume" in out
    assert main(["resume", "--state", str(tmp_path / "state"), "--by", "me", "--reason", "ok"]) == 0


def test_cli_without_alpaca_keys_fails_cleanly(tmp_path: Path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv("APCA_API_KEY_ID", raising=False)
    monkeypatch.delenv("APCA_API_SECRET_KEY", raising=False)
    assert main(["init", "--state", str(tmp_path / "s")]) == 1
    assert "APCA_API_KEY_ID" in capsys.readouterr().err

"""The quickstart example and its packaged twin (``foundry-exec demo``)."""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from foundry_exec import demo
from foundry_exec.cli import main

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "quickstart_simulated.py"


def load_example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("quickstart_simulated", EXAMPLE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up by name
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def output_of(run: object, folder: Path) -> str:
    buffer = io.StringIO()
    run(folder, buffer)  # type: ignore[operator]
    return buffer.getvalue()


def test_example_and_demo_print_the_same_week(tmp_path: Path) -> None:
    example = output_of(load_example().run, tmp_path / "example")
    packaged = output_of(demo.run, tmp_path / "demo")
    assert example == packaged
    assert "=== audit log ===" in example and "FAIL" not in example
    assert str(tmp_path) not in example  # no temp paths: output is reproducible


def test_quickstart_is_deterministic(tmp_path: Path) -> None:
    assert output_of(demo.run, tmp_path / "a") == output_of(demo.run, tmp_path / "b")


def test_quickstart_walks_through_every_scenario(tmp_path: Path) -> None:
    result = demo.run(tmp_path / "state", io.StringIO())
    assert result.statuses == {
        "mon": "traded",
        "tue": "traded",
        "wed": "strategy_error",
        "thu": "halted",
        "fri_before_resume": "halted",
        "fri_after_resume": "no_orders",
    }
    assert result.final_status == "ACTIVE"
    assert result.orders_at_broker == result.place_calls + 1  # + the rogue order


def test_example_runs_as_a_script_and_exits_zero() -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    done = subprocess.run(
        [sys.executable, str(EXAMPLE)], capture_output=True, text=True, env=env, timeout=120
    )
    assert done.returncode == 0, done.stderr
    assert "ok   no intent reached the broker twice" in done.stdout


def test_cli_demo_keeps_state_for_status_and_resume(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["demo"]) == 0
    assert "final status ACTIVE" in capsys.readouterr().out
    keep = tmp_path / "kept"
    assert main(["demo", "--keep", str(keep)]) == 0
    capsys.readouterr()
    assert main(["status", "--state", str(keep), "--events", "40"]) == 0
    out = capsys.readouterr().out
    assert "status ACTIVE" in out and "resume" in out and "halt" in out


def test_claimed_first_is_checked_at_the_moment_of_each_send(tmp_path: Path) -> None:
    """The quickstart's "claimed first" line is checked when ``place`` is called, not
    by looking at the claim store after the week."""

    seen: list[demo.ClaimCheckingBroker] = []
    original = demo.ClaimCheckingBroker.__init__

    def remember(self: demo.ClaimCheckingBroker, *args: object, **kw: object) -> None:
        original(self, *args, **kw)  # type: ignore[arg-type]
        seen.append(self)

    demo.ClaimCheckingBroker.__init__ = remember  # type: ignore[method-assign]
    try:
        demo.run(tmp_path / "state", io.StringIO())
    finally:
        demo.ClaimCheckingBroker.__init__ = original  # type: ignore[method-assign]
    (broker,) = seen
    assert len(broker.claimed_at_send) == len(broker.place_calls) == 6
    assert all(broker.claimed_at_send)

    # A send without a claim is noted as such.
    from foundry_exec import Intent, PricedOrder, Side

    claims, _ = demo.open_state_folder(tmp_path / "other")
    bare = demo.ClaimCheckingBroker(claims, prices={"AAA": 50})
    intent = Intent("intent_unclaimed", demo.WEEK[0], "AAA", Side.BUY, 1, 50)
    bare.place(PricedOrder(intent, "50.10"))
    assert bare.claimed_at_send == [False]


def test_invariant_checks_survive_python_optimize() -> None:
    """``python -O`` strips ``assert``; the quickstart's checks must not depend on it."""

    for path in (EXAMPLE, Path(demo.__file__)):
        body = path.read_text(encoding="utf-8")
        assert not [ln for ln in body.splitlines() if ln.strip().startswith("assert ")], path
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    probe = "from foundry_exec.demo import require; require(False, 'invariant broke')"
    done = subprocess.run(
        [sys.executable, "-O", "-c", probe], capture_output=True, text=True, env=env, timeout=60
    )
    assert done.returncode != 0 and "AssertionError: invariant broke" in done.stderr
    done = subprocess.run(
        [sys.executable, "-O", str(EXAMPLE)], capture_output=True, text=True, env=env, timeout=120
    )
    assert done.returncode == 0, done.stderr

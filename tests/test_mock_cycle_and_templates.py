import json
import subprocess
import sys
from pathlib import Path

import pytest
from examples.mock_cycle import run

KIT = Path(__file__).resolve().parents[1]
ORDER_TOOLS = ("sim_trade_input_order", "sim_trade_cancel_order", "sim_trade_modify_order",
               "trading_order_place", "trading_order_replace", "trading_order_cancel",
               "trading_order_confirm", "crypto_account_create_order",
               "crypto_account_cancel_order", "crypto_account_modify_order")  # fmt: skip


def test_mock_cycle_outcomes(tmp_path: Path) -> None:
    outcome = run(tmp_path)
    assert outcome.s1_intents == 6
    assert sorted(outcome.audit_rejected.values()) == ["audit_invalid"]
    assert sorted(outcome.withheld.values()) == ["stale_quote"]
    assert sorted(outcome.execution.values()) == [
        "rejected_by_broker", "submitted", "submitted", "uncertain"
    ]  # fmt: skip
    assert outcome.adjustments == ["fee 2.97", "financing 0.64"]
    assert outcome.broker_orders == 4  # 3 placed (one refused before creation) + 1 injected


def test_templates_match_the_deployed_seats() -> None:
    if not (KIT.parent / "agents").is_dir():
        pytest.skip("standalone copy: no deployed seats to compare with")
    check = subprocess.run(
        [sys.executable, str(KIT / "tools" / "sync_templates.py"), "--check"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert check.returncode == 0, check.stdout


@pytest.mark.parametrize("seat", ["researcher", "pm", "risk_auditor", "executor"])
def test_seat_configs_are_least_privilege(seat: str) -> None:
    config = json.loads((KIT / "templates" / "agents" / f"{seat}.agent.json").read_text())
    tools = config["agent"]["tools"]
    builtins = next(t for t in tools if t["type"].startswith("agent_toolset"))
    assert builtins["default_config"]["enabled"] is False
    mcp = next(t for t in tools if t["type"] == "mcp_toolset")
    assert mcp["permission_policy"]["type"] == "always_deny"
    policy = {c["name"]: c["permission_policy"]["type"] for c in mcp["configs"]}
    assert config["agent"]["skills"] == []
    for tool in ORDER_TOOLS:
        if seat == "executor" and tool in ("sim_trade_input_order", "sim_trade_cancel_order"):
            assert policy[tool] == "always_ask"
        else:
            assert policy.get(tool, "always_deny") == "always_deny", tool
    expected_vault = "moomoo-trade" if seat == "executor" else "moomoo-read"
    assert config["vault_role"] == expected_vault


def test_built_definitions_equal_the_deployed_ones() -> None:
    registry = KIT.parent / "agents" / "registry.json"
    if not registry.exists():
        pytest.skip("standalone copy: no deployment registry to compare with")
    sys.path.insert(0, str(KIT / "tools"))
    from build_definitions import SEATS, definition

    deployed = json.loads(registry.read_text())
    for seat in SEATS:
        assert definition(seat)["definition"] == deployed[seat]["definition"], seat

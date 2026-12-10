from __future__ import annotations

import ast
import io
import sys
from pathlib import Path

from foundry_exec.core.audit_log import format_event, format_events, print_audit_log
from tests.core.helpers import make

CORE = Path(__file__).resolve().parents[2] / "foundry_exec" / "core"


def test_audit_log_formats_events(tmp_path: Path) -> None:
    engine, broker, _ = make(tmp_path)
    broker.rogue_order("AAA", 1)
    engine.run_session()
    events = engine.state.events()
    text = format_events(events)
    assert "initialised" in text and "pre_trade" in text
    halt_line = next(format_event(e, width=400) for e in events if e.kind == "halt")
    assert " ! " in halt_line and "KILLED" in halt_line
    assert len(format_event(events[-1], width=20).split("  ")[-1]) < 60
    out = io.StringIO()
    print_audit_log(engine.state, limit=2, file=out)
    assert len(out.getvalue().strip().splitlines()) == 2


def test_core_modules_import_only_stdlib_and_core() -> None:
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    offenders: list[str] = []
    for path in sorted(CORE.glob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    offenders.append(f"{path.name}: relative import")
                    continue
                names = [node.module or ""]
            for name in names:
                top = name.split(".")[0]
                if name.startswith("foundry_exec.core") or top in allowed:
                    continue
                offenders.append(f"{path.name}: {name}")
    assert offenders == []

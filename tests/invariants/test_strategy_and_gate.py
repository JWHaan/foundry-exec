"""Per-order isolation, a universe nothing can widen, no lookahead, no stale prices,
and a core that needs nothing but the standard library."""

from __future__ import annotations

import ast
import subprocess
import sys
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from foundry_exec.core.data import Bar, InMemoryMarketData
from foundry_exec.core.gate import RiskLimits
from foundry_exec.core.review import APPROVE
from foundry_exec.core.strategy import StrategyContext
from foundry_exec.core.types import (
    Intent,
    PricedOrder,
    Quote,
    Side,
    SubmitResult,
    SubmitStatus,
)
from tests.invariants.helpers import MON, PRICES, Targets, at, world

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "foundry_exec" / "core"


def test_failures_are_isolated_per_order(tmp_path: Path) -> None:
    universe = ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG")
    prices = {**PRICES, "DDD": 40, "EEE": 25, "FFF": 60, "GGG": 30}
    targets = {s: 0.03 for s in universe} | {"EEE": 0.08}  # EEE breaks the 5% position limit
    w = world(tmp_path, Targets(targets, universe), prices=prices)
    w.broker.refuse(symbol="BBB")  # broker refuses one
    w.broker.stale_quotes("DDD", timedelta(minutes=20))  # one has no fresh price
    place = w.broker.place

    def adapter_with_a_bug(order: PricedOrder) -> SubmitResult:
        if order.symbol == "FFF":
            raise ValueError("execution contract: unsupported field")
        return place(order)

    w.broker.place = adapter_with_a_bug  # type: ignore[method-assign]
    report = w.engine.run_session()
    assert report.status == "traded", report.summary()
    assert set(w.broker.positions) == {"AAA", "CCC", "GGG"}  # the good orders all went
    by_symbol = {o.symbol: o.result for o in report.outcomes.values()}
    assert by_symbol["BBB"] is not None and by_symbol["FFF"] is not None
    assert by_symbol["BBB"].status is SubmitStatus.REJECTED_BY_BROKER
    assert by_symbol["FFF"].status is SubmitStatus.UNCERTAIN
    assert "ValueError" in by_symbol["FFF"].message
    assert report.rejected["DDD"] == "no_price"
    assert "position_weight" in report.rejected.values()
    assert report.guard[-1] == "post-trade clean"

    # Every gate stage isolates a poisoned item from its neighbours.
    gate = w.engine.gate
    plan = gate.plan(
        session=MON,
        targets={"AAA": 0.03, "BBB": 0.03, "CCC": float("inf")},
        positions={},
        prices={"AAA": Decimal(50), "BBB": Decimal("NaN"), "CCC": Decimal(80)},
        book_value=Decimal(100000),
        judgment=APPROVE,
        tradable=("AAA", "BBB", "CCC"),
    )
    assert [i.symbol for i in plan.intents] == ["AAA"]
    assert plan.rejected["BBB"].startswith("invalid") and plan.rejected["CCC"].startswith("invalid")
    good = Intent("intent-good", MON, "AAA", Side.BUY, 20, Decimal(50))
    zero = Intent("intent-zero", MON, "CCC", Side.BUY, 0, Decimal(80))
    risk = gate.risk_check(
        [zero, good], positions={}, prices={"AAA": Decimal(50)}, book_value=Decimal(100000)
    )
    assert [i.intent_id for i in risk.allowed] == ["intent-good"]
    sent = gate.execute(
        [PricedOrder(zero, Decimal(81)), PricedOrder(good, Decimal(51))], w.broker.place
    )
    assert sent["intent-zero"].sent is False and "claim failed" in sent["intent-zero"].reason
    assert sent["intent-good"].sent is True


def test_strategy_symbols_cannot_widen_universe(tmp_path: Path) -> None:
    # A target outside the configured universe rejects the whole output.
    w = world(tmp_path, Targets({"AAA": 0.03, "BF.B": 0.03}))
    report = w.engine.run_session()
    assert report.status == "strategy_error" and "BF.B" in report.reason
    assert w.broker.place_calls == []

    # Growing the universe from inside target_weights changes nothing this session.
    def sneaky(ctx: StrategyContext) -> dict[str, float]:
        strategy.universe = (*strategy.universe, "ZZZ")
        return {"AAA": 0.03, "ZZZ": 0.03}

    strategy = Targets(sneaky)
    w = world(tmp_path / "sneaky", strategy, prices={**PRICES, "ZZZ": 10})
    assert w.engine.run_session().status == "strategy_error"
    assert w.broker.place_calls == []

    # The gate never plans outside the tradable set, whatever the targets say.
    plan = w.engine.gate.plan(
        session=MON,
        targets={"AAA": 0.03, "ZZZ": 0.03},
        positions={"QQQ": 3},
        prices={"AAA": Decimal(50), "ZZZ": Decimal(10), "QQQ": Decimal(400)},
        book_value=Decimal(100000),
        judgment=APPROVE,
        tradable=("AAA",),
    )
    assert [i.symbol for i in plan.intents] == ["AAA"]
    assert plan.rejected == {"QQQ": "outside_universe", "ZZZ": "outside_universe"}

    # A name already held at the broker is tradable, so it can always be exited.
    w = world(tmp_path / "held", prices={**PRICES, "BF.B": 30}, positions={"BF.B": 5})
    report = w.engine.run_session()
    assert report.status == "traded"
    assert "BF.B" not in w.broker.positions or w.broker.positions["BF.B"] == 0
    assert "BF.B" in w.engine.strategy.seen[0].universe  # type: ignore[attr-defined]


class LeakyData:
    """A data source that ignores ``end`` and hands back today's and future bars."""

    def __init__(self, series: Sequence[Bar]) -> None:
        self.series = tuple(series)

    def bars(self, symbol: str, end: date, count: int) -> Sequence[Bar]:
        return self.series


def test_history_has_no_lookahead(tmp_path: Path) -> None:
    days = [MON + timedelta(days=offset) for offset in range(-30, 5)]
    series = [Bar(day, float(day.toordinal())) for day in days]  # close encodes its date
    for data in (InMemoryMarketData({"AAA": series}), LeakyData(series)):
        seen: list[tuple[float, ...]] = []

        def look(ctx: StrategyContext, seen: list[tuple[float, ...]] = seen) -> dict[str, float]:
            seen.append(ctx.history("AAA", 500))
            seen.append(ctx.history("AAA", 3))
            return {"AAA": 0.03}

        name = type(data).__name__
        w = world(tmp_path / name, Targets(look), data=data)
        w.engine.run_session()
        everything, last_three = seen
        assert everything and max(everything) < MON.toordinal(), name
        assert max(everything) == (MON - timedelta(days=1)).toordinal()
        assert list(everything) == sorted(everything)
        assert last_three == everything[-3:]

    # The context is read-only.
    ctx = w.engine.strategy.seen[0]  # type: ignore[attr-defined]
    for mapping in (ctx.positions, ctx.prices, ctx.quotes):
        try:
            mapping["AAA"] = 1  # type: ignore[index]
        except TypeError:
            continue
        raise AssertionError("a strategy could write to its context")


def test_stale_quotes_are_withheld(tmp_path: Path) -> None:
    # Engine: a stale quote keeps that name out; the others trade.
    w = world(tmp_path)
    w.broker.stale_quotes("BBB", timedelta(minutes=10))
    report = w.engine.run_session()
    assert set(w.broker.positions) == {"AAA", "CCC"}
    assert "BBB" not in w.engine.strategy.seen[0].prices  # type: ignore[attr-defined]

    # Engine: a held name without a fresh quote stops the session (the book can't be valued).
    w.broker.fresh_quotes("BBB")
    w.broker.stale_quotes("AAA", timedelta(minutes=10))
    w.clock.advance(timedelta(minutes=5))
    report = w.engine.run_session()
    assert report.status == "no_orders" and "no fresh quote for held AAA" in report.reason

    # Gate: stale, future-dated, crossed and missing quotes withhold only their order.
    now = at(MON)
    gate = w.engine.gate
    w.clock.set(now)
    limits: RiskLimits = gate.limits
    intents = [
        Intent(f"intent-{s}", MON, s, Side.BUY, 10, Decimal(50))
        for s in ("FRESH", "EDGE", "STALE", "FUTURE", "CROSSED", "MISSING")
    ]
    quotes = {
        "FRESH": Quote("FRESH", 50, Decimal("50.02"), now - timedelta(seconds=5)),
        "EDGE": Quote("EDGE", 50, Decimal("50.02"), now - limits.max_quote_age),
        "STALE": Quote(
            "STALE", 50, Decimal("50.02"), now - limits.max_quote_age - timedelta(seconds=1)
        ),
        "FUTURE": Quote("FUTURE", 50, Decimal("50.02"), now + timedelta(seconds=1)),
        "CROSSED": Quote("CROSSED", Decimal("50.05"), 50, now),
    }
    pricing = gate.price(intents, quotes)
    assert [o.symbol for o in pricing.orders] == ["FRESH", "EDGE"]
    assert dict(pricing.withheld) == {
        "intent-STALE": "stale_quote",
        "intent-FUTURE": "stale_quote",
        "intent-CROSSED": "bad_quote",
        "intent-MISSING": "no_quote",
    }


def _imports(path: Path) -> list[tuple[str, int]]:
    """(module, line) for every import in ``path``, relative ones resolved."""

    tree = ast.parse(path.read_text(), filename=str(path))
    package = ".".join(path.relative_to(ROOT).with_suffix("").parts[:-1])
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [(alias.name, node.lineno) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - node.level + 1]
                module = ".".join([*base, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            found.append((module, node.lineno))
        elif (
            isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Name) and node.func.id == "__import__")
                or (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
            )
            and node.args
        ):
            arg = node.args[0]
            name = arg.value if isinstance(arg, ast.Constant) else "<dynamic>"
            found.append((str(name), node.lineno))
    return found


def test_core_imports_only_stdlib() -> None:
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    modules = sorted(CORE.rglob("*.py"))
    assert len(modules) >= 14, "the core modules were not found"
    offenders = [
        f"{path.relative_to(ROOT)}:{line}: {name}"
        for path in modules
        for name, line in _imports(path)
        if not (
            name == "foundry_exec.core"
            or name.startswith("foundry_exec.core.")
            or name.split(".")[0] in allowed
        )
    ]
    assert offenders == []

    # And it really runs that way: import every core module with site-packages off.
    names = sorted(
        ".".join(p.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
        for p in modules
    )
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "import importlib\n"
        f"for name in {names!r}:\n"
        "    importlib.import_module(name)\n"
        "import sysconfig\n"
        "homes = {sysconfig.get_path('stdlib'), sysconfig.get_path('platstdlib')}\n"
        "def outside(m):\n"
        "    top = m.split('.')[0]\n"
        "    if top in sys.stdlib_module_names or top in ('foundry_exec', '__main__'):\n"
        "        return False\n"
        "    where = getattr(sys.modules[m], '__file__', None) or ''\n"
        "    return not any(where.startswith(h) for h in homes)\n"
        "print(sorted(m for m in list(sys.modules) if outside(m)))\n"
    )
    out = subprocess.run(
        [sys.executable, "-S", "-I", "-c", code], capture_output=True, text=True, check=False
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", out.stdout

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from foundry_exec.core.data import Bar
from foundry_exec.core.strategy import Strategy, StrategyContext, StrategyError, validate_targets
from foundry_exec.core.types import Quote
from tests.core.helpers import Fixed

DAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 15, tzinfo=UTC)


def leaky(symbol: str, count: int) -> list[Bar]:
    """A data source that (wrongly) includes today's and tomorrow's bars, unsorted."""

    days = [DAY + timedelta(days=d) for d in (1, 0, -1, -3, -2)]
    return [Bar(d, 100.0 + (d - DAY).days) for d in days]


def ctx() -> StrategyContext:
    return StrategyContext(
        session=DAY,
        now=NOW,
        book_value=1000.0,
        positions={"AAA": 2},
        prices={"AAA": 50.0},
        quotes={"AAA": Quote("AAA", "49.9", "50.1", NOW)},
        universe=("AAA",),
        _bars=leaky,
    )


def test_history_is_strictly_before_the_session_oldest_first() -> None:
    assert ctx().history("AAA", 2) == (98.0, 99.0)
    assert ctx().history("AAA", 10) == (97.0, 98.0, 99.0)
    with pytest.raises(ValueError):
        ctx().history("AAA", 0)


def test_context_is_read_only() -> None:
    c = ctx()
    with pytest.raises(TypeError):
        c.positions["AAA"] = 99  # type: ignore[index]
    with pytest.raises(TypeError):
        c.prices["BBB"] = 1.0  # type: ignore[index]
    with pytest.raises(AttributeError):
        c.book_value = 5.0  # type: ignore[misc]
    assert c.weight("AAA") == pytest.approx(0.1)
    assert c.quotes["AAA"].mid == Decimal("50.0")


def test_fixed_is_a_strategy() -> None:
    assert isinstance(Fixed(), Strategy)


@pytest.mark.parametrize(
    "bad",
    [
        {"AAA": float("nan")},
        {"AAA": True},
        {"ZZZ": 0.04},  # outside the tradable universe
        {"aaa": 0.04},
        {"AAA": 1.5},
        {3: 0.1},
        [("AAA", 0.04)],
        None,
    ],
)
def test_bad_targets_are_rejected_whole(bad: object) -> None:
    with pytest.raises(StrategyError):
        validate_targets(bad, {"AAA", "BBB"})


def test_good_targets_pass_through() -> None:
    assert validate_targets({"AAA": 0.05, "BF.B": -0.02}, {"AAA", "BF.B"}) == {
        "AAA": 0.05,
        "BF.B": -0.02,
    }

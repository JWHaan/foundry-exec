from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

import pytest

from foundry_exec.core.calendar import ET, us_equities
from foundry_exec.core.data import Bar, InMemoryMarketData, MarketData, load_csv

FRI, SAT, THANKSGIVING = date(2026, 11, 27), date(2026, 11, 28), date(2026, 11, 26)
CAL = us_equities(holidays={THANKSGIVING}, early_closes={FRI: time(13, 0)})


def test_trading_days_and_closes() -> None:
    assert CAL.is_trading_day(FRI) and not CAL.is_trading_day(SAT)
    assert not CAL.is_trading_day(THANKSGIVING)
    assert CAL.close_of(FRI) == time(13, 0) and CAL.close_of(SAT) is None
    assert CAL.next_trading_day(date(2026, 11, 25)) == FRI


def test_is_closed_and_is_open() -> None:
    assert not CAL.is_closed(FRI, datetime.combine(FRI, time(12, 59), ET))
    assert CAL.is_closed(FRI, datetime.combine(FRI, time(13, 0), ET))
    assert CAL.is_open(datetime.combine(FRI, time(10), ET))
    assert not CAL.is_open(datetime.combine(FRI, time(9), ET))
    # A non-session date counts as closed once it has passed, never before.
    assert not CAL.is_closed(SAT, datetime.combine(SAT, time(23), ET))
    assert CAL.is_closed(SAT, datetime.combine(date(2026, 11, 29), time(0, 1), ET))
    with pytest.raises(ValueError):
        CAL.is_closed(FRI, datetime(2026, 11, 27, 10))


def test_session_for_uses_exchange_time() -> None:
    late_utc = datetime.fromisoformat("2026-11-28T03:00:00+00:00")  # 22:00 ET on the 27th
    assert CAL.session_for(late_utc) == FRI


@dataclass
class Row:
    date: date
    close: float


def test_in_memory_data_accepts_common_shapes() -> None:
    days = [date(2026, 12, d) for d in (1, 2, 3, 4)]
    data = InMemoryMarketData(
        {
            "MAP": {d: 10.0 + i for i, d in enumerate(days)},
            "BARS": [Bar(d, 20.0 + i) for i, d in enumerate(days)],
            "OBJ": [Row(d, 30.0 + i) for i, d in enumerate(reversed(days))],
            "TUP": [(d, 40.0) for d in days],
        }
    )
    assert isinstance(data, MarketData)
    assert [b.close for b in data.bars("MAP", days[3], 2)] == [11.0, 12.0]
    assert [b.close for b in data.bars("BARS", days[3], 10)] == [20.0, 21.0, 22.0]
    assert [b.date for b in data.bars("OBJ", days[3], 10)] == days[:3]  # sorted by date
    assert data.bars("TUP", days[0], 5) == () and data.bars("NONE", days[3], 5) == ()
    assert data.bars("MAP", days[3], 0) == ()


def test_bad_series_are_refused() -> None:
    with pytest.raises(ValueError):
        InMemoryMarketData({"X": 5})
    with pytest.raises(ValueError):
        InMemoryMarketData({"X": [object()]})
    with pytest.raises(ValueError):
        Bar(date(2026, 1, 1), float("nan"))


def test_load_csv(tmp_path: Path) -> None:
    path = tmp_path / "closes.csv"
    path.write_text("date,symbol,close\n2026-12-01,aaa,10.5\n2026-12-02,AAA,11\n")
    data = load_csv(path)
    assert [b.close for b in data.bars("AAA", date(2026, 12, 3), 5)] == [10.5, 11.0]

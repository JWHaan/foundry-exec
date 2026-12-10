"""Load daily closes from a pandas DataFrame. Needs ``pip install 'foundry-exec[pandas]'``.

from foundry_exec.loaders.pandas import from_pandas
data = from_pandas(df)            # long: date, symbol, close columns
data = from_pandas(wide_df)       # wide: one column per symbol, dates in the index
engine = Engine(strategy, broker, claims, state, data=data)
"""

from __future__ import annotations

from typing import Any

from foundry_exec.core.data import InMemoryMarketData
from foundry_exec.loaders._common import build, require


def from_pandas(
    frame: Any,
    *,
    date_column: str = "date",
    symbol_column: str = "symbol",
    close_column: str = "close",
) -> InMemoryMarketData:
    """Daily closes from a pandas ``DataFrame`` in long or wide layout.

    Long layout is used when the frame has ``symbol_column`` and ``close_column``; the
    date comes from ``date_column`` or, if absent, the index. Otherwise the frame is
    wide: dates from ``date_column`` or the index, and every other column is a symbol.
    """

    pd = require("pandas", "pandas")
    if not isinstance(frame, pd.DataFrame):
        raise TypeError(f"expected a pandas DataFrame, got {type(frame).__name__}")
    columns = [str(c) for c in frame.columns]
    has_date = date_column in columns
    dates = frame[date_column].tolist() if has_date else list(frame.index)
    if symbol_column in columns and close_column in columns:
        symbols = frame[symbol_column].tolist()
        closes = frame[close_column].tolist()
        return build(zip(dates, symbols, closes, strict=True))
    rows: list[tuple[object, object, object]] = []
    for column in frame.columns:
        if has_date and str(column) == date_column:
            continue
        rows.extend((d, column, c) for d, c in zip(dates, frame[column].tolist(), strict=True))
    return build(rows)


__all__ = ["from_pandas"]

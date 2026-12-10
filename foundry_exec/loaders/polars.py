"""Load daily closes from a polars DataFrame. Needs ``pip install 'foundry-exec[polars]'``.

from foundry_exec.loaders.polars import from_polars
data = from_polars(df)            # long: date, symbol, close columns
data = from_polars(wide_df)       # wide: a date column, one column per symbol
"""

from __future__ import annotations

from typing import Any

from foundry_exec.core.data import InMemoryMarketData
from foundry_exec.loaders._common import build, require


def from_polars(
    frame: Any,
    *,
    date_column: str = "date",
    symbol_column: str = "symbol",
    close_column: str = "close",
) -> InMemoryMarketData:
    """Daily closes from a polars ``DataFrame`` (a ``LazyFrame`` is collected first).

    Long layout when the frame has ``symbol_column`` and ``close_column``; otherwise
    wide, with dates in ``date_column`` and one column per symbol. Polars has no index,
    so ``date_column`` is required.
    """

    pl = require("polars", "polars")
    if isinstance(frame, pl.LazyFrame):
        frame = frame.collect()
    if not isinstance(frame, pl.DataFrame):
        raise TypeError(f"expected a polars DataFrame, got {type(frame).__name__}")
    columns = list(frame.columns)
    if date_column not in columns:
        raise ValueError(f"no {date_column!r} column; pass date_column=...")
    dates = frame.get_column(date_column).to_list()
    if symbol_column in columns and close_column in columns:
        symbols = frame.get_column(symbol_column).to_list()
        closes = frame.get_column(close_column).to_list()
        return build(zip(dates, symbols, closes, strict=True))
    rows: list[tuple[object, object, object]] = []
    for column in columns:
        if column == date_column:
            continue
        values = frame.get_column(column).to_list()
        rows.extend((d, column, c) for d, c in zip(dates, values, strict=True))
    return build(rows)


__all__ = ["from_polars"]

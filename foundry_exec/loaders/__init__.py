"""Optional loaders from dataframes into ``foundry_exec.InMemoryMarketData``.

Each loader imports its library only when called, so ``import foundry_exec`` never
needs pandas or polars. Install the extra you use::

    pip install "foundry-exec[pandas]"     # foundry_exec.loaders.pandas.from_pandas
    pip install "foundry-exec[polars]"     # foundry_exec.loaders.polars.from_polars

Both accept the two common layouts:

* **long**: one row per (date, symbol) with ``date``, ``symbol`` and ``close`` columns;
* **wide**: one row per date, one column per symbol (dates in a ``date`` column or,
  for pandas, the index).

Missing closes (NaN/None) are skipped, never filled.
"""

from foundry_exec._extras import MissingExtraError

__all__ = ["MissingExtraError"]

"""pandas / polars loaders (skipped when the library is not installed)."""

from __future__ import annotations

import sys
from datetime import date

import pytest

from foundry_exec._extras import MissingExtraError
from foundry_exec.loaders._common import as_date, build

D1, D2, D3 = date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)


def test_build_skips_missing_closes_and_refuses_duplicates() -> None:
    data = build([(D1, "aaa", 10.0), (D2, "AAA", float("nan")), ("2026-12-04", "AAA", None)])
    assert [b.close for b in data.bars("AAA", D3, 5)] == [10.0]
    with pytest.raises(ValueError, match="duplicate bar"):
        build([(D1, "AAA", 1.0), (D1, "AAA", 2.0)])
    with pytest.raises(ValueError, match="not a number"):
        build([(D1, "AAA", "ten")])
    assert as_date("2026-12-02T00:00:00") == D1


def test_missing_extra_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    from foundry_exec.loaders.pandas import from_pandas
    from foundry_exec.loaders.polars import from_polars

    monkeypatch.setitem(sys.modules, "pandas", None)
    monkeypatch.setitem(sys.modules, "polars", None)
    with pytest.raises(MissingExtraError, match=r"foundry-exec\[pandas\]"):
        from_pandas(object())
    with pytest.raises(MissingExtraError, match=r"foundry-exec\[polars\]"):
        from_polars(object())


def test_importing_foundry_exec_does_not_import_dataframe_libraries() -> None:
    import subprocess

    code = (
        "import sys, foundry_exec, foundry_exec.loaders.pandas, foundry_exec.loaders.polars,"
        " foundry_exec.reviewers.openai_compat;"
        " print(sorted(m for m in ('pandas', 'polars', 'openai') if m in sys.modules))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "[]"


def test_from_pandas_long_and_wide() -> None:
    pd = pytest.importorskip("pandas")
    from foundry_exec.loaders.pandas import from_pandas

    long = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-12-02", "2026-12-03", "2026-12-02"]),
            "symbol": ["AAA", "AAA", "BBB"],
            "close": [10.0, 11.0, float("nan")],
        }
    )
    data = from_pandas(long)
    assert [(b.date, b.close) for b in data.bars("AAA", D2, 5)] == [(D1, 10.0)]
    assert [b.close for b in data.bars("AAA", date(2026, 12, 9), 5)] == [10.0, 11.0]
    assert data.symbols() == ("AAA",)  # BBB had only a missing close

    wide = pd.DataFrame(
        {"AAA": [10.0, 11.0], "BBB": [20.0, 21.0]},
        index=pd.DatetimeIndex(["2026-12-02", "2026-12-03"], name="date"),
    )
    data = from_pandas(wide)
    assert data.symbols() == ("AAA", "BBB")
    assert [b.close for b in data.bars("BBB", D2, 5)] == [20.0]  # strictly before end

    with_column = wide.reset_index()
    assert from_pandas(with_column).symbols() == ("AAA", "BBB")
    renamed = long.rename(columns={"close": "px", "symbol": "ticker"})
    assert from_pandas(renamed, close_column="px", symbol_column="ticker").symbols() == ("AAA",)
    with pytest.raises(TypeError, match="DataFrame"):
        from_pandas({"date": []})


def test_from_polars_long_wide_and_lazy() -> None:
    pl = pytest.importorskip("polars")
    from foundry_exec.loaders.polars import from_polars

    long = pl.DataFrame(
        {"date": [D1, D2, D1], "symbol": ["AAA", "AAA", "BBB"], "close": [10.0, 11.0, None]}
    )
    data = from_polars(long)
    assert [b.close for b in data.bars("AAA", D3, 5)] == [10.0, 11.0]
    assert data.symbols() == ("AAA",)

    wide = pl.DataFrame({"date": [D1, D2], "AAA": [10.0, 11.0], "BBB": [20.0, 21.0]})
    assert from_polars(wide.lazy()).symbols() == ("AAA", "BBB")
    with pytest.raises(ValueError, match="date_column"):
        from_polars(pl.DataFrame({"AAA": [1.0]}))

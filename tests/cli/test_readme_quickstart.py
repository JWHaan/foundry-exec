"""The quickstart at the top of README.md runs, with the standard library only."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

README = Path(__file__).resolve().parents[2] / "README.md"
MARKER = "<!-- readme-quickstart:"


def _blocks() -> tuple[str, str]:
    text = README.read_text(encoding="utf-8")
    after = text[text.index(MARKER) :]
    code = re.search(r"```python\n(.*?)```", after, re.S)
    output = re.search(r"```text\n(.*?)```", after, re.S)
    assert code is not None and output is not None
    return code.group(1), output.group(1)


def test_readme_quickstart_runs_and_matches_its_printed_output(tmp_path: Path) -> None:
    code, expected = _blocks()
    script = tmp_path / "quickstart.py"
    script.write_text(code, encoding="utf-8")
    # -S: no site-packages beyond the repo source, so pandas, polars and openai are absent.
    root = README.parent
    probe = f"import sys; sys.path.insert(0, {str(root)!r}); exec(open({str(script)!r}).read())"
    done = subprocess.run(
        [sys.executable, "-S", "-c", probe],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == expected


def test_readme_quickstart_imports_only_foundry_exec_and_stdlib() -> None:
    code, _ = _blocks()
    modules = set(re.findall(r"^(?:from|import) (\w+)", code, re.M))
    assert modules - set(sys.stdlib_module_names) == {"foundry_exec"}

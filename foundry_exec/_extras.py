"""Lazy imports for optional extras, with an error that says what to install."""

from __future__ import annotations

import importlib
from types import ModuleType


class MissingExtraError(ImportError):
    """An optional dependency is not installed."""


def require(module: str, extra: str) -> ModuleType:
    """Import ``module`` or explain which ``foundry-exec[extra]`` to install."""

    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise MissingExtraError(
            f"{module} is not installed; install it with: pip install 'foundry-exec[{extra}]'"
        ) from exc


__all__ = ["MissingExtraError", "require"]

"""Read the engine's append-only audit log as plain text.

Used by ``foundry-exec status`` and the quickstart. Formatting only: nothing here
writes to the log.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from typing import TextIO

from foundry_exec.core.store import EngineState, Event

#: Event kinds worth a reader's attention, shown with a marker.
NOTABLE = frozenset({"halt", "halt_kept", "resume", "strategy_error", "cancel_refused"})


def format_event(event: Event, *, width: int = 160) -> str:
    """One line: ``seq  time  kind  detail``. ``width`` caps the detail length."""

    detail = json.dumps(dict(event.detail), sort_keys=True, default=str)
    if len(detail) > width:
        detail = detail[: width - 3] + "..."
    marker = "!" if event.kind in NOTABLE else " "
    stamp = event.at.strftime("%Y-%m-%d %H:%M:%S%z")
    return f"{event.seq:>5} {marker} {stamp}  {event.kind:<22} {detail}"


def format_events(events: Iterable[Event], *, width: int = 160) -> str:
    return "\n".join(format_event(e, width=width) for e in events)


def print_audit_log(
    state: EngineState, *, limit: int | None = None, width: int = 160, file: TextIO | None = None
) -> None:
    """Print the most recent ``limit`` events (all when None), oldest first."""

    print(format_events(state.events(limit), width=width), file=file or sys.stdout)


__all__ = ["NOTABLE", "format_event", "format_events", "print_audit_log"]

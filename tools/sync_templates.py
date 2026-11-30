"""Copy the pinned seat prompts, configs and submit schemas into ``templates/``.

The seat cards in ``templates/agents/*.md`` are hand-written, except for the block
between the ``PINNED PROMPT`` markers, which must equal the deployed prompt byte for byte.
Run from the repository root:

    python reusable/tools/sync_templates.py          # rewrite the copies
    python reusable/tools/sync_templates.py --check  # exit 1 if any copy has drifted

Outside the Foundry repository (``agents/`` absent) there is nothing to sync from, and
``--check`` exits 0 with a note.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
REPO = KIT.parent
TEMPLATES = KIT / "templates"


@dataclass(frozen=True)
class Seat:
    key: str  # directory under agents/
    card: str  # card file under templates/agents/
    schema: str  # file under schemas/


SEATS = (
    Seat("researcher", "researcher_v6.md", "researcher_review.schema.json"),
    Seat("pm", "pm_v4.md", "pm_decision.schema.json"),
    Seat("risk_auditor", "risk_auditor_v6.md", "risk_review.schema.json"),
    Seat("executor", "executor_v2.md", "execution_report.schema.json"),
)

BEGIN = re.compile(r"<!-- BEGIN PINNED PROMPT sha256=[0-9a-f]{64} -->\n")
END = "<!-- END PINNED PROMPT -->"
HASH_ROW = re.compile(r"^\| Prompt SHA-256 \| `([0-9a-f]{64})` \|$", re.MULTILINE)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def rendered_card(card_text: str, prompt: bytes) -> str:
    """The card with its pinned block replaced by ``prompt``.

    The hand-written ``Prompt SHA-256`` row must already name the prompt's hash: it is
    copied from the deployment register, so a mismatch means the card is stale or the
    prompt changed without a deployment. Neither is fixed silently.
    """

    rows = HASH_ROW.findall(card_text)
    if rows != [sha256(prompt)]:
        raise ValueError(
            f"card Prompt SHA-256 row {rows} does not match the prompt {sha256(prompt)}"
        )
    start = BEGIN.search(card_text)
    end = card_text.find(END)
    if start is None or end < start.end():
        raise ValueError("card is missing its PINNED PROMPT markers")
    body = prompt.decode("utf-8")
    if not body.endswith("\n"):
        body += "\n"
    marker = f"<!-- BEGIN PINNED PROMPT sha256={sha256(prompt)} -->\n"
    return (
        card_text[: start.start()] + marker + "````markdown\n" + body + "````\n" + card_text[end:]
    )


def expected_files() -> dict[Path, bytes]:
    """Every template file this script owns, with the content it should have."""

    files: dict[Path, bytes] = {}
    for seat in SEATS:
        prompt = (REPO / "agents" / seat.key / "system.md").read_bytes()
        card = TEMPLATES / "agents" / seat.card
        files[card] = rendered_card(card.read_text("utf-8"), prompt).encode("utf-8")
        config = REPO / "agents" / seat.key / "agent.json"
        files[TEMPLATES / "agents" / f"{seat.key}.agent.json"] = config.read_bytes()
        schema = REPO / "schemas" / seat.schema
        files[TEMPLATES / "schemas" / seat.schema] = schema.read_bytes()
    envelope = REPO / "schemas" / "envelope.schema.json"
    files[TEMPLATES / "schemas" / envelope.name] = envelope.read_bytes()
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="report drift, write nothing")
    args = parser.parse_args(argv)
    if not (REPO / "agents").is_dir():
        print("no agents/ directory next to reusable/: nothing to sync (standalone copy)")
        return 0
    drifted: list[str] = []
    for path, content in expected_files().items():
        current = path.read_bytes() if path.exists() else None
        if current == content:
            continue
        drifted.append(str(path.relative_to(REPO)))
        if not args.check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    if args.check and drifted:
        print("templates have drifted from the deployed seats:\n  " + "\n  ".join(drifted))
        print("run: python reusable/tools/sync_templates.py")
        return 1
    print(("updated " if drifted else "in sync ") + f"{len(expected_files())} template files")
    return 0


if __name__ == "__main__":
    sys.exit(main())

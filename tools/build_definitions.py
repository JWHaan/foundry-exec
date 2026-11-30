"""Build the four Qoder Cloud agent definitions from ``templates/``. No network.

    python tools/build_definitions.py            # writes build/<seat>.definition.json
    python tools/build_definitions.py --stdout   # prints them instead

Each definition is the seat's ``agent`` block from ``<seat>.agent.json``, plus the pinned
prompt as ``system`` and a custom submit tool whose ``input_schema`` is the seat's JSON
Schema: the same shape Foundry's deployer sends to ``POST /agents``. Review the output,
then create the agents yourself (see README.md). The script verifies that each prompt
still hashes to the value pinned in its card, and refuses to build otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
AGENTS = KIT / "templates" / "agents"
SCHEMAS = KIT / "templates" / "schemas"
SEATS = {
    "researcher": ("researcher_v6.md", "researcher_review"),
    "pm": ("pm_v4.md", "pm_decision"),
    "risk_auditor": ("risk_auditor_v6.md", "risk_review"),
    "executor": ("executor_v2.md", "execution_report"),
}
PINNED = re.compile(
    r"<!-- BEGIN PINNED PROMPT sha256=([0-9a-f]{64}) -->\n````markdown\n(.*?)````\n"
    r"<!-- END PINNED PROMPT -->",
    re.DOTALL,
)


def pinned_prompt(card: Path) -> str:
    match = PINNED.search(card.read_text("utf-8"))
    if match is None:
        raise ValueError(f"{card.name}: no pinned prompt; run tools/sync_templates.py")
    digest, prompt = match.groups()
    if hashlib.sha256(prompt.encode("utf-8")).hexdigest() != digest:
        raise ValueError(f"{card.name}: pinned prompt does not match its sha256")
    return prompt


def definition(seat: str) -> dict[str, object]:
    card, artifact = SEATS[seat]
    config = json.loads((AGENTS / f"{seat}.agent.json").read_text("utf-8"))
    agent = dict(config["agent"])
    agent["system"] = pinned_prompt(AGENTS / card)
    schema = json.loads((SCHEMAS / f"{artifact}.schema.json").read_text("utf-8"))
    agent["tools"] = [
        *agent["tools"],
        {
            "type": "custom",
            "name": f"submit_{artifact}",
            "description": "Submit the complete seat payload for validation. No envelope. "
            "Correct formatting once if the orchestrator returns a validation error.",
            "input_schema": schema,
        },
    ]
    return {
        "seat": seat,
        "deadline_s": config["deadline_s"],
        "vault_role": config["vault_role"],
        "prompt_sha256": hashlib.sha256(agent["system"].encode("utf-8")).hexdigest(),
        "definition": agent,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stdout", action="store_true")
    args = parser.parse_args(argv)
    out = KIT / "build"
    for seat in SEATS:
        text = json.dumps(definition(seat), indent=2, sort_keys=True) + "\n"
        if args.stdout:
            sys.stdout.write(text)
        else:
            out.mkdir(exist_ok=True)
            (out / f"{seat}.definition.json").write_text(text, "utf-8")
    if not args.stdout:
        print(f"wrote {len(SEATS)} definitions to {out.relative_to(KIT)}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Write `tool_specs.json`: B0 and gateway tools, from FiveFold's own request models.

The driver's environment cannot hold the `fivefold` package: CrewAI 1.15.45 needs
pydantic below 2.13 and FiveFold needs 2.14.3 or later. So this script runs in the core
environment and writes each tool's name, description and JSON schema, taken from the same
specs `fivefold.agents.tools.baseline_tools` builds its tools from. The driver reads the
file. A preflight test regenerates it and compares.

    uv run --frozen python experiments/external-agents/crewai/export_tool_specs.py [--check]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fivefold.agents.tools import BASELINE_TOOLS, MEMORY_TOOL, STATUS_TOOLS
from fivefold.gateway.tools import MEMORY_TOOL as GATEWAY_MEMORY_TOOL
from fivefold.gateway.tools import TOOLS as GATEWAY_TOOLS

PATH = Path(__file__).resolve().parent / "tool_specs.json"


def specs() -> dict[str, Any]:
    groups = (("base", BASELINE_TOOLS), ("status", STATUS_TOOLS), ("memory", (MEMORY_TOOL,)))
    return {
        "source": "fivefold.agents.tools and fivefold.gateway.tools",
        "tools": [
            {
                "name": spec.name,
                "group": group,
                "description": spec.description,
                "input_schema": spec.model.model_json_schema(),
            }
            for group, tools in groups
            for spec in tools
        ]
        + [
            {
                "name": spec.name,
                "group": "gateway",
                "description": spec.description,
                "input_schema": spec.input_schema(),
            }
            for spec in (*GATEWAY_TOOLS, GATEWAY_MEMORY_TOOL)
        ],
    }


def render() -> str:
    return json.dumps(specs(), indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the file is out of date")
    args = parser.parse_args()
    text = render()
    if args.check:
        if PATH.read_text(encoding="utf-8") != text:
            print(f"{PATH.name} is out of date: run this script without --check", file=sys.stderr)
            return 1
        return 0
    PATH.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

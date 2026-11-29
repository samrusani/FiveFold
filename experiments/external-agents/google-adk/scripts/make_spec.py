"""Write a driver spec file from a FiveFold scenario. Run it in FiveFold's environment:

    uv run --frozen python experiments/external-agents/google-adk/scripts/make_spec.py \\
        --scenario scenarios/dev/dev-001-single-po.yaml --contract C2 --out spec.json

The driver's own environment cannot import FiveFold (see `fivefold_adk_driver/spec.py`), so
this is where B0's tool surface is built, from the same objects FiveFold's agent uses:
`fivefold.agents.tools.BASELINE_TOOLS` and `STATUS_TOOLS` (name, description, request
model of `fivefold.domain.api`) and LangChain's `convert_to_openai_tool`, which turns each
into the JSON schema FiveFold's agent shows its model (langchain-core 1.8.0,
`langchain_core/utils/function_calling.py`).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from langchain_core.tools import StructuredTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from fivefold.agents.tools import BASELINE_TOOLS, STATUS_TOOLS
from fivefold.domain.contracts import Capability, Contract
from fivefold.domain.scenario import Scenario, load_scenario_file


async def _unused(**arguments: Any) -> str:
    raise NotImplementedError("a schema holder only")


def baseline_surface(contract: Contract) -> list[dict[str, Any]]:
    """B0's tools at `contract`, as the model sees them."""
    specs = BASELINE_TOOLS + (STATUS_TOOLS if contract.has(Capability.STATUS) else ())
    surface: list[dict[str, Any]] = []
    for spec in specs:
        tool = StructuredTool.from_function(
            coroutine=_unused, name=spec.name, description=spec.description, args_schema=spec.model
        )
        function = convert_to_openai_tool(tool)["function"]
        surface.append(
            {
                "name": function["name"],
                "description": function["description"],
                "parameters": function["parameters"],
            }
        )
    return surface


def build_spec(scenario: Scenario, contract: Contract) -> dict[str, Any]:
    params = scenario.params
    return {
        "task": scenario.task,
        "max_steps": scenario.budget.max_agent_steps,
        "timeouts": {
            "t_ms": params.dispatch_timeout_ms,
            "tool_wait_ms": params.tool_wait_ms,
            "max_wait_ms": params.max_wait_ms,
        },
        "baseline_tools": baseline_surface(contract),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    parser.add_argument("--scenario", type=Path, required=True)
    parser.add_argument("--contract", choices=[str(level) for level in Contract], required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    spec = build_spec(load_scenario_file(args.scenario), Contract(args.contract))
    args.out.write_text(json.dumps(spec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

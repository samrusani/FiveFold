"""The episode spec: what the driver needs from FiveFold, as a JSON file.

The driver does not import FiveFold: ADK pins `google-genai<3` and FiveFold pins
`langchain-google-genai==4.5.0`, which needs `google-genai>=3.2`, so the two cannot share an
environment. `scripts/make_spec.py` runs in FiveFold's environment and writes this file:

- `task`: the scenario's task text, the one FiveFold's own agent receives;
- `max_steps`: the scenario's `max_agent_steps`, the cap on model calls;
- `timeouts`: T, the gateway write wait and the longest status wait, in ms (0005, 0008);
- `baseline_tools`: B0's tools, as FiveFold's agent shows them to its model: the name and
  description of `fivefold.agents.tools` and the JSON schema LangChain builds from the
  request model of `fivefold.domain.api`. Empty for G1 and G2, whose tools come from the
  gateway's `tools/list`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Timeouts:
    t_ms: int
    tool_wait_ms: int
    max_wait_ms: int


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    """The JSON schema of the tool's arguments, as the model sees it."""


@dataclass(frozen=True)
class Spec:
    task: str
    max_steps: int
    timeouts: Timeouts
    baseline_tools: tuple[ToolSpec, ...]


def load_spec(path: Path) -> Spec:
    """Read a spec file. Raises `ValueError` for anything missing or mistyped."""
    data = json.loads(path.read_text(encoding="utf-8"))
    try:
        timeouts = data["timeouts"]
        return Spec(
            task=_text(data["task"]),
            max_steps=_positive(data["max_steps"]),
            timeouts=Timeouts(
                _positive(timeouts["t_ms"]),
                _nonnegative(timeouts["tool_wait_ms"]),
                _nonnegative(timeouts["max_wait_ms"]),
            ),
            baseline_tools=tuple(
                ToolSpec(
                    _text(tool["name"]),
                    _text(tool["description"]),
                    _object(tool["parameters"]),
                )
                for tool in data["baseline_tools"]
            ),
        )
    except (KeyError, TypeError) as error:
        raise ValueError(f"{path}: not a driver spec: {error!r}") from None


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise TypeError(f"expected a non-empty string, got {value!r}")
    return value


def _positive(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise TypeError(f"expected a positive integer, got {value!r}")
    return value


def _nonnegative(value: object) -> int:
    if type(value) is not int or value < 0:
        raise TypeError(f"expected a non-negative integer, got {value!r}")
    return value


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"expected an object, got {value!r}")
    return value

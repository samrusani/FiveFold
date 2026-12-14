"""The parts of a FiveFold scenario file the driver reads: its task text and timings.

The driver does not import `fivefold`, so it reads the YAML directly. `task` is the text
FiveFold's own agent starts from (`WorkerSpec.task`, `Scenario.task`); `params` holds the
dispatch timeout T, the gateway's write wait and the longest status wait (0005, 0008). The
defaults are those of `fivefold.domain.scenario.Params`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class Scenario:
    task: str
    t_ms: int
    tool_wait_ms: int
    max_wait_ms: int
    max_agent_steps: int


def load(path: Path) -> Scenario:
    data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    params = data.get("params") or {}
    return Scenario(
        task=str(data["task"]),
        t_ms=int(params.get("dispatch_timeout_ms", 2_000)),
        tool_wait_ms=int(params.get("tool_wait_ms", 2_500)),
        max_wait_ms=int(params.get("max_wait_ms", 60_000)),
        max_agent_steps=int(data["budget"]["max_agent_steps"]),
    )

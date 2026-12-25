"""B0: CrewAI tools that call the simulator's HTTP API (record 0008).

One `BaseTool` subclass per tool of `tool_specs.json`, which holds the name, description
and JSON schema of each of `fivefold.agents.tools.BASELINE_TOOLS`. The names, fields and
replies are the simulator API's: a tool POSTs its arguments to `/api/<name>` with the
run's agent token in `Authorization: Bearer`, and returns the reply body as JSON text.

As in FiveFold's own agent, a call waits at most `wait_ms + T` for its answer. No answer
in that time, a failed connection or a 5xx status is an error. CrewAI hands a tool's
error to the model as text (`Error executing tool: ...`); it has no retry policy of its
own for tools, so nothing here retries.

Checked in crewai 1.15.45: `crewai.tools.BaseTool` (`name`, `description`, `args_schema`,
abstract `_run`); `crewai.utilities.pydantic_schema_utils.create_model_from_schema`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from crewai.tools import BaseTool
from crewai.utilities.pydantic_schema_utils import create_model_from_schema
from pydantic import PrivateAttr

from fivefold_crewai.scenario import Scenario

SPECS = Path(__file__).resolve().parents[2] / "tool_specs.json"
"""Next to `pyproject.toml`; the Dockerfile copies it to the same relative place."""


class SimulatorError(RuntimeError):
    """A call to the simulator got no usable answer."""


class SimulatorTool(BaseTool):
    """One simulator API call as a CrewAI tool."""

    _client: httpx.Client = PrivateAttr()
    _token: str = PrivateAttr()
    _t_ms: int = PrivateAttr()

    def bind(self, client: httpx.Client, token: str, t_ms: int) -> SimulatorTool:
        self._client = client
        self._token = token
        self._t_ms = t_ms
        return self

    def _run(self, **kwargs: Any) -> str:
        wait_ms = kwargs.get("wait_ms") or 0
        timeout = (int(wait_ms) + self._t_ms) / 1000
        try:
            response = self._client.post(
                f"/api/{self.name}",
                json=kwargs,
                headers={"authorization": f"Bearer {self._token}"},
                timeout=timeout,
            )
        except httpx.TimeoutException:
            raise SimulatorError(f"{self.name}: no answer within {timeout:g} s") from None
        except httpx.HTTPError as error:
            raise SimulatorError(f"{self.name}: the connection failed: {error}") from None
        if response.status_code >= 500:
            raise SimulatorError(f"{self.name}: the simulator answered {response.status_code}")
        return json.dumps(response.json(), sort_keys=True)


def load_specs(path: Path = SPECS) -> list[dict[str, Any]]:
    return list(json.loads(path.read_text(encoding="utf-8"))["tools"])


def baseline_tools(
    simulator_url: str,
    token: str,
    scenario: Scenario,
    *,
    status: bool,
    memory: bool = False,
    specs: list[dict[str, Any]] | None = None,
) -> tuple[list[BaseTool], httpx.Client]:
    """B0's tools; `status` adds C1's status tools. The caller closes the client."""
    client = httpx.Client(base_url=simulator_url, trust_env=False)
    groups = {"base"} | ({"status"} if status else set()) | ({"memory"} if memory else set())
    tools: list[BaseTool] = []
    for spec in specs if specs is not None else load_specs():
        if spec["group"] not in groups:
            continue
        schema = create_model_from_schema(spec["input_schema"], model_name=f"{spec['name']}_args")
        tool = SimulatorTool(name=spec["name"], description=spec["description"], args_schema=schema)
        tools.append(tool.bind(client, token, scenario.t_ms))
    return tools, client

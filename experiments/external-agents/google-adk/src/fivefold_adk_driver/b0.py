"""B0's tools as ADK `BaseTool`s: each one posts to the simulator's HTTP API.

The simulator API's tool names, fields and replies stay as they are (0008). A tool's
declaration is the name, description and JSON schema FiveFold's own agent shows its model
(`spec.ToolSpec`), set through `FunctionDeclaration.parameters_json_schema`, so no ADK
schema conversion rewrites it.

Checked in google-adk 2.15.1 (`google/adk/tools/base_tool.py`): `BaseTool.__init__(*, name,
description, ...)`, `_get_declaration() -> FunctionDeclaration | None` and
`run_async(*, args, tool_context)`. Checked in google-genai (`google/genai/types.py`):
`FunctionDeclaration(name=, description=, parameters_json_schema=)`. Checked in httpx 0.28.1:
`AsyncClient.post(url, json=, headers=)`, `Response.json()`, `HTTPError`.

Transport failures. FiveFold's agent runs its tools in a LangGraph tool node whose default
retry policy sends the same request again, up to 3 attempts in all, when a call times out,
the connection fails or the simulator answers 5xx (`fivefold.agents.tools`, 0008). ADK has
no such retry. Without one, a call whose answer is lost (F2 in B0) ends the run or is left to
the model, and no scripted replay can match B0's expected cells. So the tool repeats the
same request up to `attempts` times, with no pause between them (a pause needs a wall-clock
wait, which lint bans here; LangGraph waits 0.5 s, then 1 s, with jitter). That retry is the
driver's, not ADK's. After the last attempt the tool returns an error object to the model, as
ADK does for any tool that raises nothing.
"""

from __future__ import annotations

import asyncio
from typing import Any, override

import httpx
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from fivefold_adk_driver.spec import Timeouts, ToolSpec


class SimulatorTool(BaseTool):
    """One simulator API call as an ADK tool."""

    def __init__(
        self,
        spec: ToolSpec,
        client: httpx.AsyncClient,
        *,
        token: str,
        timeouts: Timeouts,
        attempts: int,
    ) -> None:
        super().__init__(name=spec.name, description=spec.description)
        self._spec = spec
        self._client = client
        self._token = token
        self._timeouts = timeouts
        self._attempts = attempts

    @override
    def _get_declaration(self) -> types.FunctionDeclaration:
        return types.FunctionDeclaration(
            name=self._spec.name,
            description=self._spec.description,
            parameters_json_schema=self._spec.parameters,
        )

    @override
    async def run_async(self, *, args: dict[str, Any], tool_context: ToolContext) -> Any:
        wait_ms = args.get("wait_ms", 0)
        wait = max(0, min(wait_ms, self._timeouts.max_wait_ms)) if type(wait_ms) is int else 0
        timeout_s = (wait + self._timeouts.t_ms) / 1000
        failure = "no attempt was made"
        for _ in range(self._attempts):
            try:
                response = await asyncio.wait_for(
                    self._client.post(
                        f"/api/{self.name}",
                        json=args,
                        headers={"authorization": f"Bearer {self._token}"},
                    ),
                    timeout_s,
                )
            except TimeoutError:
                failure = f"no answer within {round(timeout_s * 1000)} ms"
                continue
            except httpx.HTTPError as error:
                failure = f"the connection to the simulator failed: {error}"
                continue
            if response.status_code >= 500:
                failure = f"the simulator answered {response.status_code}"
                continue
            try:
                return response.json()
            except ValueError:
                return {"error": "bad_answer", "message": response.text}
        return {"error": "transport_failure", "message": f"{self.name}: {failure}"}

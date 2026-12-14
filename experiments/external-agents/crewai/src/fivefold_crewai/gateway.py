"""Use CrewAI native MCP tools and allow the scenario's full wait on status tools."""

from __future__ import annotations

import math
from typing import Any

from crewai import Agent
from crewai.mcp.client import MCP_TOOL_EXECUTION_TIMEOUT
from crewai.mcp.config import MCPServerHTTP
from crewai.tools import BaseTool
from crewai.tools.mcp_native_tool import MCPNativeTool
from pydantic import PrivateAttr

from fivefold_crewai.scenario import Scenario


class _WaitableStatus(MCPNativeTool):
    _scenario: Scenario = PrivateAttr()

    async def _run_async(self, **kwargs: Any) -> Any:
        wait_ms = kwargs.get("wait_ms", 0)
        if type(wait_ms) is not int or not 0 < wait_ms <= self._scenario.max_wait_ms:
            return await super()._run_async(**kwargs)
        seconds = math.ceil((wait_ms + self._scenario.t_ms) / 1000)
        if seconds <= MCP_TOOL_EXECUTION_TIMEOUT:
            return await super()._run_async(**kwargs)

        def client_for_status() -> Any:
            client = self._client_factory()
            client.execution_timeout = seconds
            return client

        # The copy gives only this invocation a longer deadline. CrewAI still opens
        # and closes the session and chooses which failures to retry.
        tool = self.model_copy()
        tool._client_factory = client_for_status
        return await MCPNativeTool._run_async(tool, **kwargs)


def gateway_tools(agent: Agent, url: str, scenario: Scenario) -> list[BaseTool]:
    """Restore tool names and extend only status calls that outlast the native limit."""
    discovered = agent.get_mcp_tools([MCPServerHTTP(url=url, streamable=True)])
    tools: list[BaseTool] = []
    for tool in discovered:
        if not isinstance(tool, MCPNativeTool):
            raise TypeError(f"expected a native MCP tool, got {type(tool).__name__}")
        if tool.args_schema is not None and "wait_ms" in tool.args_schema.model_fields:
            status = _WaitableStatus(
                client_factory=tool._client_factory,
                tool_name=tool.original_tool_name,
                tool_schema={"args_schema": tool.args_schema, "description": tool.description},
                server_name=tool.server_name,
                server_reference=tool.server_reference,
            )
            status._scenario = scenario
            tool = status
        tool.name = tool.original_tool_name
        tools.append(tool)
    return tools

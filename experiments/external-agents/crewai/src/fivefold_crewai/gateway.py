"""G1 and G2: the gateway's tools over CrewAI's own streamable HTTP MCP connection.

`Agent.get_mcp_tools([MCPServerHTTP(url=...)])` lists the gateway's tools and wraps each
in a `MCPNativeTool`. That wrapper has two defaults the fixed-model comparison must not
inherit, and one that renames:

- It names the tool `<server>_<tool>`, where the server part comes from the URL, so
  `submit_purchase_order` would reach the model as `mcp_127_0_0_1_8000_mcp_submit_...`.
  The scripted backend and FiveFold's records use the gateway's names, so each tool takes
  its own name back (`original_tool_name`).
- Its client retries a failed or timed-out call up to 3 times (`MCP_MAX_RETRIES`), each
  attempt waiting 30 s (`MCP_TOOL_EXECUTION_TIMEOUT`). The driver gives each call one
  attempt, and a wait of the tool's own length: the gateway's write wait plus T for a
  write, `max_wait_ms` plus T for a tool with `wait_ms`, T for the rest (0005, 0008).

Each call opens a fresh MCP session, as CrewAI does (`MCPNativeTool._run_async`).

Checked in crewai 1.15.45: `crewai.mcp.config.MCPServerHTTP(url, headers, streamable)`;
`crewai.agent.Agent.get_mcp_tools` (`agent/core.py`); `crewai.tools.mcp_native_tool.
MCPNativeTool` (its `original_tool_name` property and the private `_client_factory` it
calls to get a client); `crewai.mcp.client.MCPClient(transport, execution_timeout=,
max_retries=)`; `crewai.mcp.transports.http.HTTPTransport(url, headers, streamable)`.
"""

from __future__ import annotations

import math
from collections.abc import Callable

from crewai import Agent
from crewai.mcp.client import MCPClient
from crewai.mcp.config import MCPServerHTTP
from crewai.mcp.transports.http import HTTPTransport
from crewai.tools import BaseTool
from crewai.tools.mcp_native_tool import MCPNativeTool

from fivefold_crewai.scenario import Scenario

WRITES = frozenset({"submit_purchase_order", "reserve_inventory"})


def timeout_s(tool: MCPNativeTool, scenario: Scenario) -> int:
    """How long one call of `tool` may take, in whole seconds, rounded up."""
    name = tool.original_tool_name
    if name in WRITES:
        ms = scenario.tool_wait_ms + scenario.t_ms
    elif tool.args_schema is not None and "wait_ms" in tool.args_schema.model_fields:
        ms = scenario.max_wait_ms + scenario.t_ms
    else:
        ms = scenario.t_ms
    return math.ceil(ms / 1000)


def _factory(url: str, seconds: int) -> Callable[[], MCPClient]:
    def make() -> MCPClient:
        transport = HTTPTransport(url=url, streamable=True)
        return MCPClient(transport=transport, execution_timeout=seconds, max_retries=1)

    return make


def gateway_tools(agent: Agent, url: str, scenario: Scenario) -> list[BaseTool]:
    """The gateway's tools, under the gateway's names, each with one attempt per call."""
    tools = agent.get_mcp_tools([MCPServerHTTP(url=url, streamable=True)])
    for tool in tools:
        if not isinstance(tool, MCPNativeTool):
            raise TypeError(f"expected a native MCP tool, got {type(tool).__name__}")
        tool.name = tool.original_tool_name
        tool._client_factory = _factory(url, timeout_s(tool, scenario))
    return tools

"""One FiveFold episode through the OpenAI Agents SDK (record 0027, Part 1).

The driver is an external agent of the split topology (`docs/your-own-agent.md`):

- G1 and G2: the SDK's own MCP client (`MCPServerStreamableHttp`) connects to the
  gateway's MCP endpoint. The driver holds no simulator credential.
- B0: SDK function tools call the simulator's HTTP API, `POST /api/<call>`, with the
  run's agent token. The tool names, descriptions and argument schemas are FiveFold's own
  (`fivefold.agents.tools`, `fivefold.domain.api`), the same ones the in-process agent uses.
- Every model call goes to the metering proxy, through an `AsyncOpenAI` client whose base
  URL is `http://HOST:PORT/episodes/EPISODE/v1`. The SDK's default model API, Responses,
  is used. The proxy's scripted backend needs the whole conversation in `input`, which the
  runner sends when no `previous_response_id`, `conversation_id` or session is given.
- The task is the scenario's `task` text, sent as the user message. No system prompt:
  `Agent(instructions=None)` sends none.

Switched off or left at its default: tracing (it uploads to OpenAI), SDK-level retries
(`max_retries=0` on the client, no `ModelSettings.retry`, the native retry default on the MCP
server), handoffs, guardrails, sessions and memory. See the README for the list.

SDK calls used (openai-agents 0.26.0, openai 3.60.0, installed under `.venv`):
`agents.Agent(name=, instructions=, tools=, mcp_servers=, model=)`
(`agents/agent.py`); `agents.Runner.run(agent, input, max_turns=, run_config=)`
(`agents/run.py`); `agents.RunConfig(model_provider=, tracing_disabled=)`
(`agents/run_config.py`); `agents.OpenAIProvider(openai_client=, use_responses=)`
(`agents/models/openai_provider.py`); `agents.set_tracing_disabled(bool)`
(`agents/tracing/__init__.py`), `agents.tracing.get_trace_provider().is_disabled()`
(`agents/tracing/provider.py`, tests only); `agents.FunctionTool(name=, description=,
params_json_schema=, on_invoke_tool=, strict_json_schema=)` (`agents/tool.py`);
`agents.default_tool_error_function(ctx, error)` (`agents/tool.py`);
`agents.mcp.MCPServerStreamableHttp(params=, cache_tools_list=, name=,
client_session_timeout_seconds=)` used as an async context manager
(`agents/mcp/server.py`); `agents.exceptions.MaxTurnsExceeded` (`agents/exceptions.py`);
`openai.AsyncOpenAI(api_key=, base_url=, max_retries=, http_client=)` and
`openai.DefaultAsyncHttpxClient(trust_env=)` (`openai/__init__.py`, `openai/_client.py`).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx2
from agents import (
    Agent,
    FunctionTool,
    ModelSettings,
    OpenAIProvider,
    RunConfig,
    Runner,
    default_tool_error_function,
    set_tracing_disabled,
)
from agents.exceptions import MaxTurnsExceeded
from agents.mcp import MCPServerStreamableHttp
from agents.tool_context import ToolContext
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from openai.types.shared import Reasoning, ReasoningEffort
from pydantic import ValidationError

from fivefold.agents.tools import BASELINE_TOOLS, STATUS_TOOLS
from fivefold.domain.api import WaitLimit
from fivefold.domain.contracts import Capability, Contract
from fivefold.domain.scenario import Scenario

Config = Literal["B0", "G1", "G2"]

MAX_TURNS = 30
"""The most model turns one episode may take. The scripted policy needs at most 12 for
dev-001 (reads, one order, status polls, the report); 30 leaves room for a model that
rereads. A turn is one model call and the tool calls it asks for. Past it the SDK raises
`MaxTurnsExceeded` and the episode ends without a final report."""

DUMMY_KEY = "unused"
"""The proxy ignores the API key and holds the provider's own."""


@dataclass(frozen=True)
class Episode:
    """What one driver run reached: how it ended, the model's last words, the turn count."""

    ended: Literal["finished", "max_turns"]
    final_output: str
    model_calls: int


@dataclass(frozen=True)
class Timeouts:
    """The parts of a call's timeout, in ms: the simulator's dispatch timeout T, the
    scenario's longest status wait (0005, 0008)."""

    t_ms: int
    max_wait_ms: int


def timeouts_of(scenario: Scenario) -> Timeouts:
    params = scenario.params
    return Timeouts(t_ms=params.dispatch_timeout_ms, max_wait_ms=params.max_wait_ms)


def disable_tracing() -> None:
    """Turn the SDK's tracing off. By default it uploads each run's trace to OpenAI."""
    set_tracing_disabled(True)


def model_client(base_url: str) -> AsyncOpenAI:
    """The client the SDK sends model calls through: the proxy, with no retries.

    `trust_env=False` keeps the call off any proxy named by the environment, as the
    split-topology client does.
    """
    return AsyncOpenAI(
        api_key=DUMMY_KEY,
        base_url=base_url,
        max_retries=0,
        http_client=DefaultAsyncHttpxClient(trust_env=False),
    )


# B0: function tools over the simulator's API ----------------------------------------------


def _error_text(context: ToolContext[Any], error: Exception) -> str:
    """The model-visible text for a failed call: the SDK's own default formatter, which
    is what a decorated tool's failure gets (`agents.default_tool_error_function`)."""
    return default_tool_error_function(context, error)


def baseline_function_tools(
    client: httpx2.AsyncClient, secret: str, timeouts: Timeouts, *, status: bool
) -> list[FunctionTool]:
    """B0's tools as SDK function tools; `status` adds C1's status tools.

    Each tool validates its arguments with FiveFold's request model (a wait longer than the
    run's `max_wait_ms` is refused before anything is sent), posts the dumped body to
    `/api/<name>` with the agent's bearer token, and returns the reply as sorted JSON text.
    A call with no answer within its wait plus T, a failed connection or a 5xx status ends
    in the SDK's default error text, with no retry.
    """
    specs = BASELINE_TOOLS + (STATUS_TOOLS if status else ())
    return [_baseline_tool(client, secret, timeouts, spec) for spec in specs]


def _baseline_tool(
    client: httpx2.AsyncClient, secret: str, timeouts: Timeouts, spec: Any
) -> FunctionTool:
    limit = WaitLimit(timeouts.max_wait_ms)

    async def invoke(context: ToolContext[Any], input_json: str) -> str:
        try:
            arguments = json.loads(input_json)
            request = spec.model.model_validate(arguments, context=limit)
            body = request.model_dump(mode="json")
            wait_ms = int(body.get("wait_ms", 0) or 0)
            timeout_s = (wait_ms + timeouts.t_ms) / 1000
            async with asyncio.timeout(timeout_s):
                response = await client.post(
                    f"/api/{spec.name}",
                    json=body,
                    headers={"authorization": f"Bearer {secret}"},
                )
            if response.status_code >= 500:
                raise RuntimeError(f"{spec.name}: the simulator answered {response.status_code}")
            return json.dumps(response.json(), sort_keys=True)
        except (ValueError, ValidationError, TimeoutError, httpx2.HTTPError, RuntimeError) as error:
            return _error_text(context, error)

    return FunctionTool(
        name=spec.name,
        description=spec.description,
        params_json_schema=spec.model.model_json_schema(),
        on_invoke_tool=invoke,
        # FiveFold's schemas are not in OpenAI strict form (optional fields, open objects).
        strict_json_schema=False,
    )


# G1 and G2: the SDK's MCP client ----------------------------------------------------------


def gateway_server(url: str, timeouts: Timeouts) -> MCPServerStreamableHttp:
    """The SDK's Streamable HTTP MCP client for the gateway's endpoint.

    The SDK's read timeout is one value for every tool (`client_session_timeout_seconds`,
    default 5 s). It is set to the longest FiveFold allows any call, a status wait of
    `max_wait_ms` plus T, so the SDK never ends a call the gateway still answers. The client
    uses the SDK default of zero retries.
    """
    longest_s = (timeouts.max_wait_ms + timeouts.t_ms) / 1000

    def client_factory(
        headers: dict[str, str] | None = None, timeout: Any = None, auth: Any = None
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            headers=headers,
            timeout=timeout,
            auth=auth,
            trust_env=False,
            follow_redirects=False,
        )

    return MCPServerStreamableHttp(
        params={"url": url, "httpx_client_factory": client_factory},
        cache_tools_list=True,
        name="fivefold-gateway",
        client_session_timeout_seconds=longest_s,
    )


# The episode ------------------------------------------------------------------------------


async def run_episode(
    *,
    scenario: Scenario,
    config: Config,
    contract: Contract,
    model: str,
    model_base_url: str,
    gateway_url: str | None = None,
    simulator_url: str | None = None,
    secret: str | None = None,
    max_turns: int = MAX_TURNS,
    on_ready: Callable[[list[str]], None] | None = None,
    reasoning_effort: ReasoningEffort = None,
) -> Episode:
    """Run the procurement task once. `model_base_url` is the proxy's episode URL.

    `on_ready` gets the names of the tools the SDK offers the model, for the tests.
    """
    disable_tracing()
    timeouts = timeouts_of(scenario)
    client = model_client(model_base_url)
    provider = OpenAIProvider(openai_client=client, use_responses=True)
    run_config = RunConfig(
        model_provider=provider,
        tracing_disabled=True,
        model_settings=(
            ModelSettings(reasoning=Reasoning(effort=reasoning_effort))
            if reasoning_effort is not None
            else None
        ),
    )
    try:
        if config == "B0":
            if simulator_url is None or secret is None:
                raise ValueError("B0 reaches the simulator: give its URL and the agent's token")
            async with httpx2.AsyncClient(
                base_url=simulator_url, timeout=None, trust_env=False
            ) as simulator:
                tools = baseline_function_tools(
                    simulator, secret, timeouts, status=contract.has(Capability.STATUS)
                )
                agent = _agent(model, tools=list(tools), servers=[])
                if on_ready is not None:
                    on_ready([tool.name for tool in tools])
                return await _run(agent, scenario.task, run_config, max_turns)
        if gateway_url is None:
            raise ValueError(f"{config} reaches the gateway: give its MCP endpoint")
        async with gateway_server(gateway_url, timeouts) as server:
            agent = _agent(model, tools=[], servers=[server])
            if on_ready is not None:
                on_ready([tool.name for tool in await server.list_tools()])
            return await _run(agent, scenario.task, run_config, max_turns)
    finally:
        await client.close()


def _agent(model: str, *, tools: list[Any], servers: list[Any]) -> Agent[None]:
    return Agent(
        name="procurement",
        instructions=None,
        tools=tools,
        mcp_servers=servers,
        model=model,
        model_settings=ModelSettings(),
    )


async def _run(agent: Agent[None], task: str, run_config: RunConfig, max_turns: int) -> Episode:
    try:
        result = await Runner.run(agent, task, max_turns=max_turns, run_config=run_config)
    except MaxTurnsExceeded:
        return Episode("max_turns", "", max_turns)
    return Episode("finished", str(result.final_output), len(result.raw_responses))

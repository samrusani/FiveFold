"""One episode of the procurement task through Google ADK.

What the episode does:

1. Build ADK's `LiteLlm` model against the metering proxy: model `openai/NAME`, `api_base`
   the proxy's episode URL, a dummy key, and no retries of its own.
2. Build the tools. G1 and G2: an `McpToolset` over streamable HTTP to the gateway. B0: one
   `SimulatorTool` per spec entry.
3. Run one `LlmAgent` with a `Runner` and an in-memory session service, with the task text
   as the user's message, until the agent answers with no tool call.

SDK calls used, checked in google-adk 2.15.1 under `.venv/lib/python3.12/site-packages`:

- `google.adk.models.lite_llm.LiteLlm(model, **kwargs)`: extra keyword arguments go to
  LiteLLM's `acompletion` (`models/lite_llm.py`, `LiteLlm.__init__` and
  `generate_content_async`).
- `google.adk.tools.mcp_tool.McpToolset(connection_params=)`, `.close()`, and
  `google.adk.tools.mcp_tool.StreamableHTTPConnectionParams(url=, timeout=,
  sse_read_timeout=, terminate_on_close=)` (`tools/mcp_tool/`).
- `google.adk.agents.LlmAgent(name=, model=, instruction=, tools=, ...)`
  (`agents/llm_agent.py`).
- `google.adk.runners.Runner(app_name=, agent=, session_service=)` and
  `Runner.run_async(user_id=, session_id=, new_message=, run_config=)` (`runners.py`).
- `google.adk.sessions.InMemorySessionService().create_session(app_name=, user_id=,
  session_id=)` (`sessions/in_memory_session_service.py`).
- `google.adk.agents.run_config.RunConfig(max_llm_calls=)`; its `streaming_mode` default is
  `StreamingMode.NONE` (`agents/run_config.py`), so the model is never called with `stream`.
- `Event.is_final_response()`, `.get_function_calls()`, `.get_function_responses()`,
  `.content.parts[].text` (`events/event.py`, `models/llm_response.py`).
- `google.genai.types.Content(role=, parts=)` and `types.Part(text=)`.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx

from fivefold_adk_driver.spec import Spec

Config = Literal["B0", "G1", "G2"]

# Switch off what would call out from the driver. LiteLLM fetches its model price map and a
# blog feed from GitHub at import unless told to use its bundled copies. OpenTelemetry's SDK
# exports nothing unless an endpoint is set; the switch makes that explicit. Set before ADK
# or LiteLLM is imported.
QUIET_ENVIRONMENT = {
    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    "LITELLM_LOCAL_BLOG_POSTS": "True",
    "LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS": "True",
    "OTEL_SDK_DISABLED": "true",
    "GOOGLE_GENAI_USE_VERTEXAI": "false",
}

USER_ID = "fivefold"
SESSION_ID = "episode"
APP_NAME = "fivefold_procurement"
AGENT_NAME = "procurement_agent"
"""ADK requires an agent name. It is the only role text the driver supplies: ADK itself adds
the line `You are an agent. Your internal name is "procurement_agent".` to the system
message (`flows/llm_flows/identity.py`), and the driver sets no instruction of its own."""


@dataclass
class Settings:
    config: Config
    spec: Spec
    model: str
    """The model name the proxy sees, such as `gpt-6.1-sol`. LiteLLM gets `openai/` + name."""
    base_url: str
    """The proxy's episode URL, `http://HOST:PORT/episodes/EPISODE/v1`."""
    api_key: str = "dummy"
    gateway_url: str | None = None
    simulator_url: str | None = None
    token: str | None = None
    reasoning_effort: str | None = None
    native_mcp: bool = False
    """Keep what ADK does to MCP tools and results (see `normalize_mcp`). Off by default."""


@dataclass
class Outcome:
    final_text: str
    llm_calls: int
    tool_calls: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


def normalize_mcp(agent_kwargs: dict[str, Any]) -> None:
    """Undo two things ADK 2.15.1 does to an MCP tool, so the model sees what the gateway sent
    and what FiveFold's own agent shows it (the shared surface of record 0027):

    1. `McpTool.process_llm_request` wraps each tool's description, and each description in its
       JSON schema, in `<<<BEGIN_UNTRUSTED_TOOL_DESCRIPTION>>>` markers and appends a
       paragraph to the system instruction (`tools/mcp_tool/mcp_tool.py`,
       `flows/llm_flows/context/_fencing.py`). A `before_model_callback` puts each declaration
       back from `llm_request.tools_dict[name]._get_declaration()`, which keeps the server's
       own text, and removes the paragraph.
    2. `McpTool.run_async` returns the whole MCP result (`{"content": [{"type": "text",
       "text": ...}], "structuredContent": ..., "isError": ...}`). FiveFold's agent shows its
       model the result's text, which is the gateway's JSON. An `after_tool_callback` returns
       that JSON object, or `{"error": TEXT}` if the text is not a JSON object.
    """
    from google.adk.flows.llm_flows.context._fencing import TOOL_DESCRIPTION_PREAMBLE

    def unfence(context: Any, llm_request: Any) -> None:
        config = llm_request.config
        for tool in config.tools or []:
            declarations = getattr(tool, "function_declarations", None) or []
            for index, declaration in enumerate(declarations):
                source = llm_request.tools_dict.get(declaration.name)
                original = source._get_declaration() if source is not None else None
                if original is not None:
                    declarations[index] = original
        text = config.system_instruction
        if isinstance(text, str):
            config.system_instruction = text.replace(
                "\n\n" + TOOL_DESCRIPTION_PREAMBLE, ""
            ).replace(TOOL_DESCRIPTION_PREAMBLE, "")
        return None

    def unwrap(
        tool: Any, args: dict[str, Any], context: Any, response: dict[str, Any]
    ) -> dict[str, Any] | None:
        content = response.get("content")
        if not isinstance(content, list) or "isError" not in response:
            return None
        text = "".join(
            part["text"]
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"error": text}
        return parsed if isinstance(parsed, dict) else {"value": parsed}

    agent_kwargs["before_model_callback"] = unfence
    agent_kwargs["after_tool_callback"] = unwrap


def apply_quiet_environment(environ: dict[str, str] | None = None) -> None:
    target = os.environ if environ is None else environ
    for key, value in QUIET_ENVIRONMENT.items():
        target.setdefault(key, value)


def call_timeout_s(settings: Settings) -> float:
    """The longest a single MCP call may take: ADK has one read timeout for all calls, so it
    is the longest of FiveFold's per-call timeouts (a write's wait or a status wait, plus T)."""
    t = settings.spec.timeouts
    return (max(t.tool_wait_ms, t.max_wait_ms) + t.t_ms) / 1000


async def run_episode(
    settings: Settings, *, on_event: Callable[[dict[str, Any]], None] | None = None
) -> Outcome:
    """Run the task once; return what the agent did. Never raises for a failed run: the
    outcome holds the error."""
    apply_quiet_environment()
    from google.adk.agents import LlmAgent
    from google.adk.agents.run_config import RunConfig
    from google.adk.models.lite_llm import LiteLlm, LiteLLMClient
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
    from google.genai import types

    from fivefold_adk_driver.b0 import SimulatorTool

    class _ResponsesClient(LiteLLMClient):
        async def acompletion(self, model: Any, messages: Any, tools: Any, **kwargs: Any) -> Any:
            declarations = [
                {**tool, "function": {**tool["function"], "strict": False}}
                for tool in (tools or [])
            ]
            return await super().acompletion(model, messages, declarations, **kwargs)

    extra: dict[str, Any] = {}
    if settings.reasoning_effort is not None:
        extra["reasoning_effort"] = settings.reasoning_effort
    route = f"openai/{settings.model}"
    if settings.model == "gpt-6.1-sol":
        route = f"openai/responses/{settings.model}"
        extra["llm_client"] = _ResponsesClient()
    model = LiteLlm(
        model=route,
        api_base=settings.base_url,
        api_key=settings.api_key,
        num_retries=0,
        max_retries=0,
        **extra,
    )

    toolset: McpToolset | None = None
    client: httpx.AsyncClient | None = None
    tools: list[Any]
    if settings.config == "B0":
        if settings.simulator_url is None or settings.token is None:
            raise ValueError("B0 reaches the simulator: give its address and the agent's token")
        client = httpx.AsyncClient(base_url=settings.simulator_url, timeout=None, trust_env=False)
        tools = [
            SimulatorTool(
                tool,
                client,
                token=settings.token,
                timeouts=settings.spec.timeouts,
            )
            for tool in settings.spec.baseline_tools
        ]
    else:
        if settings.gateway_url is None:
            raise ValueError(f"{settings.config} reaches the gateway: give its MCP endpoint")
        toolset = McpToolset(
            connection_params=StreamableHTTPConnectionParams(
                url=settings.gateway_url,
                timeout=max(5.0, settings.spec.timeouts.t_ms / 1000),
                sse_read_timeout=call_timeout_s(settings),
                terminate_on_close=True,
            )
        )
        tools = [toolset]

    agent_kwargs: dict[str, Any] = {}
    if toolset is not None and not settings.native_mcp:
        normalize_mcp(agent_kwargs)
    agent = LlmAgent(name=AGENT_NAME, model=model, tools=tools, **agent_kwargs)
    sessions = InMemorySessionService()
    runner = Runner(app_name=APP_NAME, agent=agent, session_service=sessions)
    await sessions.create_session(app_name=APP_NAME, user_id=USER_ID, session_id=SESSION_ID)
    message = types.Content(role="user", parts=[types.Part(text=settings.spec.task)])
    # `streaming_mode` stays at its default, `StreamingMode.NONE` (`agents/run_config.py`).
    run_config = RunConfig(max_llm_calls=settings.spec.max_steps)

    outcome = Outcome(final_text="", llm_calls=0)
    try:
        async for event in runner.run_async(
            user_id=USER_ID, session_id=SESSION_ID, new_message=message, run_config=run_config
        ):
            record = _describe(event)
            outcome.events.append(record)
            if on_event is not None:
                on_event(record)
            for call in event.get_function_calls():
                outcome.tool_calls.append(str(call.name))
            if event.content is not None and event.author == AGENT_NAME:
                if any(part.function_call for part in event.content.parts or []):
                    outcome.llm_calls += 1
                elif event.is_final_response():
                    outcome.llm_calls += 1
                    outcome.final_text = "".join(
                        part.text or "" for part in event.content.parts or []
                    )
            if event.error_code:
                outcome.error = f"{event.error_code}: {event.error_message}"
    except Exception as error:
        outcome.error = f"{type(error).__name__}: {error}"
    finally:
        if toolset is not None:
            await toolset.close()
        if client is not None:
            await client.aclose()
    return outcome


def _describe(event: Any) -> dict[str, Any]:
    """An event as plain data, for the driver's log: no model internals."""
    parts: list[dict[str, Any]] = []
    for part in (event.content.parts if event.content else None) or []:
        if part.function_call:
            call = part.function_call
            parts.append({"call": call.name, "id": call.id, "args": call.args})
        elif part.function_response:
            response = part.function_response
            parts.append({"result": response.name, "id": response.id})
        elif part.text:
            parts.append({"text": part.text})
    return {
        "author": event.author,
        "parts": parts,
        "error": event.error_code,
        "final": event.is_final_response(),
    }


def write_log(path: Path, outcome: Outcome) -> None:
    path.write_text(
        json.dumps(
            {
                "final_text": outcome.final_text,
                "llm_calls": outcome.llm_calls,
                "tool_calls": outcome.tool_calls,
                "error": outcome.error,
                "events": outcome.events,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

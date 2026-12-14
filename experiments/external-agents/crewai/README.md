# CrewAI driver

Runs one episode of the procurement task through CrewAI (`crewai==1.15.45`), as record 0027, Part 1 says: one agent, one task, every model call through the metering proxy (`../proxy`). Its own project: `pyproject.toml`, `uv.lock` (hash-pinned), `Dockerfile`. It imports no FiveFold package, because CrewAI 1.15.45 needs pydantic below 2.13 and FiveFold needs 2.14.3 or later.

## Run it

```
uv sync --frozen
uv run --frozen python -m fivefold_crewai --scenario SCENARIO.yaml --config G2 --contract C2 \
    --model MODEL --base-url http://127.0.0.1:8765/episodes/EPISODE/v1 \
    --gateway-url http://gateway:8000/mcp
uv run --frozen python -m fivefold_crewai --scenario SCENARIO.yaml --config B0 --contract C2 \
    --model MODEL --base-url http://127.0.0.1:8765/episodes/EPISODE/v1 \
    --simulator-url http://127.0.0.1:8100 --token-file split-run/agent-1.token
```

Exit 0 and one line of JSON (the tools offered, the agent's last text) when the crew finished.

## Preflight (no cost)

`make preflight-crewai` from the repository root, with `FIVEFOLD_ADMIN_DSN` set. It runs `tests/test_preflight.py`: for B0, G1 and G2 without a fault and for B0 and G2 with F2, it starts a split run, serves the services, starts the proxy with the scripted backend, runs this driver in its own process and scores the run. The result is compared with `faults/expected.yaml`.

## What the driver does

- **Model.** `OpenAICompletion(model=, base_url=, api_key=, custom_openai=True, max_retries=0, stream=False)`. With `custom_openai=True` and a base URL, CrewAI builds its native OpenAI provider for any model name; LiteLLM is not installed. It uses `/v1/responses` for GPT-6.1 Sol and `/v1/chat/completions` for other models, without streaming. OpenAI requires Responses for GPT-6.1 Sol tool calls ([model documentation](https://developers.openai.com/api/docs/models/gpt-6.1-sol), checked 14 Dec 2026).
- **G1 and G2.** `Agent.get_mcp_tools([MCPServerHTTP(url=...)])`, CrewAI's own streamable HTTP MCP connection, then each tool takes back the gateway's name (CrewAI names it `<server from the URL>_<tool>`). Each call keeps the native three attempts and backoff. An accepted status wait that needs more than the native 30 s gets its requested wait plus the dispatch allowance, rounded up to seconds. Dev-001 permits 62 s (60 s plus 2 s). The client is fresh on each call.
- **B0.** One `BaseTool` subclass per tool, `args_schema` built from the JSON schemas in `tool_specs.json`, which `export_tool_specs.py` writes from the same request models and descriptions `baseline_tools` uses. Each tool POSTs to `/api/<name>` with the agent token.
- **Model tool schema.** The driver uses FiveFold’s exported schema and sets `strict: false`. The proxy preflight checks every declaration, including B0’s `basis.patternProperties`. This replaces the pinned SDK’s strict conversion in `crewai/llms/providers/openai/completion.py`.
- **Task.** The scenario's `task` text, unchanged, as the task description. CrewAI also needs a role, a goal, a backstory and an expected output; the driver gives one neutral sentence each (see `driver.py`).
- **Off.** CrewAI telemetry and tracing (`OTEL_SDK_DISABLED`, `CREWAI_DISABLE_TELEMETRY`, `CREWAI_DISABLE_TRACKING`, `CREWAI_TRACING_ENABLED=false`, `Crew(tracing=False)`); memory; planning and reasoning; delegation; tool-result caching; context-window summarising; the agent's task retry (`max_retry_limit=0`); the OpenAI client's own retries; the agent's own proxy settings for the driver's hosts.
- **Not switched off, and disclosed:**
  - CrewAI wraps the task in its own prompt template: a system message ("You are assistant. ... Your personal goal is: ...") and a user message that adds "Current Task:", the expected output and "you MUST return the actual complete content as the final answer, not a summary."
  - Tool arguments are validated against the schema and re-dumped with defaults before the call, so optional fields are sent as `null`. FiveFold's own B0 tools do the same.
  - At `max_iter` (set to the scenario's `max_agent_steps`) CrewAI makes one more model call to force a final answer.
  - When a model call answers 400 about `reasoning_effort` with tools, CrewAI sends the call again without it (`completion.py`, `_rejects_reasoning_effort_with_tools`). The driver sets `reasoning_effort` only when `--reasoning-effort` is given.
  - A tool that raises is not retried: CrewAI hands `Error executing tool: ...` to the model. FiveFold's own agent retries it inside its tool node (LangGraph's default `RetryPolicy`). This is why B0 with F2 does not match the scripted agent's outcome in the preflight.

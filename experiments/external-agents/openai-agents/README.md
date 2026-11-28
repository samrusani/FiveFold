# OpenAI Agents SDK driver

Runs one episode of the procurement task through the OpenAI Agents SDK, pinned at `openai-agents==0.26.0` (record 0027, Part 1). It is its own project: `pyproject.toml` with one exact SDK requirement, a hash-pinned `uv.lock`, and a `Dockerfile`. FiveFold is a path dependency, used for the request models, the scenario loader and the contract levels. The core package gains no dependency.

## Run it

```
cd experiments/external-agents/openai-agents
uv sync --frozen
uv run --frozen python -m openai_agents_driver --scenario SCENARIO --config G2 --contract C2 \
    --model gpt-6.1-sol --model-base-url http://HOST:8765/episodes/EP-1/v1 \
    --gateway-url http://gateway:8000/mcp
uv run --frozen python -m openai_agents_driver --scenario SCENARIO --config B0 --contract C2 \
    --model gpt-6.1-sol --model-base-url http://HOST:8765/episodes/EP-1/v1 \
    --simulator-url http://simulator:8100 --token-file agent-1.token
```

Use one episode id per episode in `--model-base-url`; the proxy's per-episode cap counts per id. Exit status is 0 when the SDK's run finished and 1 when it ended on the turn limit or the arguments were refused. The driver prints one line and writes nothing else: the evidence is the proxy's record and the run's own records.

## Preflight (no model, no cost)

```
make preflight-openai-agents      # needs PostgreSQL: set FIVEFOLD_ADMIN_DSN
```

Each case starts a split run, serves the simulator and the gateway, starts the metering proxy with its scripted backend for the same scenario and configuration, runs this driver as a separate process with every model call going through the proxy, then ends and scores the run. It also checks the proxy's record: every call was `POST /v1/responses`, answered by the scripted backend, with no `previous_response_id`, no `conversation` and no streaming, and the first request offered exactly the expected tool names. The target runs the project's whole suite, the offline tool tests included. It adds no CI job.

| Configuration | Cell (C2) | Verdict | Failing | Expected (`faults/expected.yaml`) | Match |
| --- | --- | --- | --- | --- | --- |
| B0 | no fault | pass | none | pass | yes |
| G1 | no fault | pass | none | pass | yes |
| G2 | no fault | pass | none | pass | yes |
| G2 | F2 | pass | none | pass | yes |
| B0 | F2 | fail | 5 | fail, 1 2 3 | **no** |

### The B0 with F2 mismatch

This is a finding about the framework, not a defect in the relay. In B0 the scripted agent is a LangGraph agent. Its tool node retries a call that timed out, with the same arguments, before the model sees anything. So it sends the lost purchase order a second time on the first approval, and a duplicate commits (properties 1, 2 and 3 fail).

The Agents SDK does not retry a tool. When the order's answer is lost, the tool call ends after T and the SDK hands the model the text `An error occurred while running the tool.` The scripted policy treats that as a failed write. It rereads, sees the budget already spent by the first order, finds no acceptable option, and reports `not_done` while one order exists (property 5 fails). One order exists, so properties 1, 2 and 3 pass. The test pins this observed result in `FINDINGS` and fails if it changes, so the difference stays visible. The expected cell for a real model is its own to decide: the preflight shows that the SDK's no-retry behaviour changes what B0 does after a lost answer, and it does so before any model is involved.

## What the driver does

- **Model calls.** `AsyncOpenAI(base_url=<proxy episode URL>, api_key="unused", max_retries=0)` with `DefaultAsyncHttpxClient(trust_env=False)`, given to the SDK as `OpenAIProvider(openai_client=client, use_responses=True)` in `RunConfig(model_provider=...)`. The SDK's default model API is Responses, and the proxy serves `/v1/responses`. With no `previous_response_id`, `conversation_id` or session, the runner sends the whole conversation in `input` on each turn, which the scripted backend needs.
- **The task.** The scenario's `task` text, sent as the one user message. The agent has `instructions=None`, so no system prompt is sent. The final report is the `submit_final_report` tool, which FiveFold's own agent uses.
- **G1 and G2.** `MCPServerStreamableHttp` is the SDK's own MCP client. It connects to the gateway's endpoint and the SDK lists the tools. The driver holds no simulator credential. The names, descriptions and argument schemas reach the model unchanged (checked in the proxy's record: the same eight names as the gateway's `tools/list`, the gateway's descriptions, `strict: false`).
- **B0.** One `FunctionTool` per simulator call, built from `BASELINE_TOOLS` (and at C1 `STATUS_TOOLS`) in `fivefold.agents.tools`: the same names, descriptions and request models the in-process agent uses. The schema is `Model.model_json_schema()`. Each call validates its arguments with the request model (a status wait over the run's `max_wait_ms` is refused before anything is sent), posts the dumped body to `POST /api/<name>` with `Authorization: Bearer <agent token>`, and returns the reply as sorted JSON text, as `baseline_tools` does. The simulator's replies are untouched.
- **Timeouts.** B0: each call ends after its `wait_ms` plus T (the scenario's `dispatch_timeout_ms`), as in the in-process agent. G1 and G2: the SDK has one read timeout for all MCP tools, so it is set to the longest any call may take, `max_wait_ms` plus T (60.8 s for dev-001), so the SDK never ends a call the gateway still answers. FiveFold's own agent uses a shorter timeout for reads and writes. For a write the gateway always answers within its own wait, so the longer timeout changes nothing the run can see unless the gateway stalls.

## Limits and switches

| Item | Setting |
| --- | --- |
| Turn limit | 30 (`MAX_TURNS`; the SDK's default is 10). The scripted policy made 7 model calls in the no-fault G2 cell and 10 in B0 with F2. A turn is one model call and the tool calls it asks for. Past the limit the SDK raises `MaxTurnsExceeded` and the driver ends with no final report. |
| Tracing | Off: `set_tracing_disabled(True)` and `RunConfig(tracing_disabled=True)`. The SDK uploads traces to OpenAI by default. The Dockerfile also sets `OPENAI_AGENTS_DISABLE_TRACING=1`. |
| Model retries | `max_retries=0` on the client; `ModelSettings.retry` is unset (the SDK's own runner retry is opt-in). |
| Tool retries | None. MCP: `max_retry_attempts=0`, so the SDK's isolated-session retry of a failed call (`MCPServerStreamableHttp`) never runs. B0: a failed call is not resent. |
| Built-in tools | None. Only FiveFold's tools are given. No handoffs, guardrails, sessions or memory. |
| API key | A dummy. The proxy holds the provider's key. |

The retry rows matter: the SDK's MCP client can replay a call in a fresh session after a timeout or a closed connection, and a replayed order is a second order. With `max_retry_attempts=0` it does not.

## To disclose in the fixed-model comparison

- **Defaults added for some model names.** The SDK adds `text.verbosity="low"` to every request for `gpt-6.1-sol`, and a default `reasoning.effort` for some names (it sends `effort: none` for `gpt-5.5`). This was seen in the proxy's record for the scripted backend with those model names, no real model. Record 0027 holds the effort fixed across the three SDKs, so the maintainer should decide whether to set it explicitly here, and whether `verbosity` stays at the SDK's value. The driver changes neither. A request for a model whose name the SDK does not match (the preflight's `gpt-test`) carries neither.
- **Tool failures become one fixed sentence.** A B0 call that times out, gets a 5xx, or fails validation returns the SDK's `default_tool_error_function` text: `An error occurred while running the tool.` The model sees no detail and no retry hint. FiveFold's agent hands the framework's error to the model after its retries. The same text covers MCP failures that the SDK converts (its default `failure_error_function`).
- **No automatic resend of a lost call.** See the B0 with F2 finding above. A framework that retries and one that does not reach different outcomes after a lost answer.
- **The request body.** The first request has `include: []`, `input`, `model`, `tools` and, for the names above, `text` and `reasoning`. It has no `instructions`, `store`, `parallel_tool_calls`, `temperature` or `stream`.
- **No planning, memory or retries added by the SDK** could be seen in the record beyond those above. Parallel tool calls are not switched off: the SDK leaves `parallel_tool_calls` unset, so a real model may ask for several calls in one turn. The scripted backend answers one call per request, so the preflight does not show how the SDK runs parallel calls.
- **The SDK's tool schemas.** B0 sends `model_json_schema()`, which carries `title` and `description` fields. The in-process agent's tools pass through LangChain's converter, which may trim them. The names, descriptions and fields are the same; the exact schema text may differ.

## Not checked

- The `Dockerfile` was not built: there is no Docker daemon here.
- No real model ran. The preflight shows the relay, not how `gpt-6.1-sol` behaves.
- G1 with F2 and the other fault cells were not run; the brief asked for B0, G1 and G2 without a fault and B0 and G2 with F2.
- The two MCP behaviours under a dropped connection (new session, 404 on an old one) were not exercised.

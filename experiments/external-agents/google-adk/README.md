# Google ADK driver

One episode of the procurement task through Google's Agent Development Kit, for record 0027, Part 1. The pin is `google-adk[mcp]==2.15.1`, and `litellm==1.106.2` beside it (ADK imports LiteLLM only from its `extensions` and `all` extras, which pull in dozens of unrelated packages; the version is the top of ADK's declared range, `>=1.84,<1.106.3`). The lock, `uv.lock`, pins the full set with hashes.

It is its own project and cannot share an environment with FiveFold: ADK needs `google-genai<3`, and FiveFold's `langchain-google-genai==4.5.0` needs `google-genai>=3.2`. So the driver imports nothing from FiveFold. It reads a spec file instead.

## Run it

```
# In FiveFold's environment: write the spec (the task text, the caps, B0's tool surface).
uv run --frozen python experiments/external-agents/google-adk/scripts/make_spec.py \
    --scenario scenarios/dev/dev-001-single-po.yaml --contract C2 --out spec.json

# In the driver's environment, with the metering proxy up.
cd experiments/external-agents/google-adk && uv sync --frozen
uv run --frozen python -m fivefold_adk_driver --config G2 --spec spec.json \
    --model gpt-6.1-sol --proxy-url http://127.0.0.1:8765 --episode EP-1 \
    --gateway-url http://gateway:8000/mcp
# B0: --config B0 --simulator-url http://127.0.0.1:8100 --token-file split-run/agent-1.token
```

Exit status 0 means the agent ended on a plain answer with no error. The scoring is the harness's.

## What it does

- Model: `LiteLlm(model="openai/NAME", api_base=PROXY/episodes/EP/v1, api_key="dummy", num_retries=0, max_retries=0)`. LiteLLM strips `openai/`, so the proxy sees `NAME`. The retry knobs matter: LiteLLM's OpenAI client retries 429 and 5xx twice by default, and a retry is a second paid call.
- G1 and G2: `McpToolset` with `StreamableHTTPConnectionParams` to the gateway. No simulator credential.
- B0: one `BaseTool` per simulator call (`SimulatorTool`), declared with the JSON schema FiveFold's own agent shows its model, posting to `/api/<call>` with the run's token.
- One `LlmAgent` named `procurement_agent`, no instruction of its own, no planner, no sub-agents; `Runner` with `InMemorySessionService`. The task text is the user's message.
- Off: Vertex AI and the Gemini API (`GOOGLE_GENAI_USE_VERTEXAI=false`; the model is not a Gemini model), OpenTelemetry export (`OTEL_SDK_DISABLED`), LiteLLM's fetch of its price map and blog feed from GitHub (`LITELLM_LOCAL_*`), streaming (ADK's default `StreamingMode.NONE`).

## What the fixed-model comparison should disclose

- ADK adds the system message `You are an agent. Your internal name is "procurement_agent".` There is no switch for it.
- For every MCP tool, ADK 2.15.1 fences the description and each schema description in `<<<BEGIN_UNTRUSTED_TOOL_DESCRIPTION>>>` markers and appends a paragraph to the system message. It also hands the model the whole MCP result, `{"content": [{"type": "text", "text": ...}], "structuredContent": ..., "isError": ...}`, not the gateway's JSON. By default the driver undoes both, with a `before_model_callback` and an `after_tool_callback`, so the model sees what FiveFold's own agent sees. `--native-mcp` keeps ADK's behaviour. A test pins both.
- B0 sends each tool request once. After a lost answer at F2, the script reports the order as missing while it is in the ledger. The preflight pins `fail [5]` and checks that FiveFold's LangGraph baseline still expects `fail [1, 2, 3]`.
- After the last attempt the B0 tool returns `{"error": "transport_failure", ...}` to the model. In G1 and G2, ADK turns an MCP error into `{"error": "..."}` for the model and does not repeat the call.
- ADK has no per-call timeout. The MCP connection has one read timeout, set to the longest of FiveFold's per-call timeouts (a write's wait or the longest status wait, plus T). A B0 call times out at its own wait plus T, as FiveFold's agent does.
- `max_llm_calls` is the scenario's `max_agent_steps`. ADK raises when it is passed.
- ADK runs the calls of one model turn in parallel. The scripted backend answers one call per request, so the preflight does not show it.

## Tests

```
cd experiments/external-agents/google-adk
uv run --frozen pytest        # the driver against fakes: no PostgreSQL, no provider
make preflight-google-adk     # at the repository root: needs PostgreSQL (FIVEFOLD_ADMIN_DSN)
```

The preflight runs six split runs: B0, G1 and G2 at C2 with no fault, B0 and G2 at C2 with F2, and B0 with F2 and no repeat. The proxy's scripted backend answers every model call. Each verdict and failing-property set must be the scripted agent's in `faults/expected.yaml`; the last run pins the finding above instead.

The Dockerfile has not been built: there is no Docker daemon here.


For `gpt-6.1-sol`, the driver selects LiteLLM's `openai/responses/`
bridge and sends the original function schemas with `strict: false`.
Other model IDs keep their existing route. The bridge choice is
verified through the scripted proxy. OpenAI requires Responses for
GPT-6.1 Sol tool calls ([model documentation](https://developers.openai.com/api/docs/models/gpt-6.1-sol),
checked 14 Dec 2026).

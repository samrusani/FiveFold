# Part 2 purchase tool schemas

The [offline regression](../tests/unit/test_provider_tool_schemas.py) captures the actual HTTP JSON built by the pinned SDKs for the eight model IDs in [ADR 0027](adr/0027-external-evaluation-protocol.md#part-2-models) and its [local amendment](../experiments/external-agents/pre-run-amendment.md). It exercises the regular dev-001 purchase surface in B0 with C1 status tools enabled and in G2. G1 lists the same schemas as G2. The test uses dummy credentials and synthetic responses at the async HTTP client.

All four adapters send the tool names and required purchase fields. In B0, `approval_id` and `basis` are required. In G2, the `based_on` array is optional in the schema. Gateway admission checks the supplied read IDs against the action's dependencies. All providers send a required `claims` array, with `intent_id` and `status` required inside each claim. The status enum is `done`, `not_done` or `unknown`, and `effect_ids` is an optional string array. Runtime validation checks one claim per task intent and requires actual effects for `done`.

| Adapter and locked SDK | Observed request |
| --- | --- |
| `langchain-ollama` 1.1.0 and `ollama` 0.6.3 | `/api/chat` preserves required fields and the nested claim enum. It drops top-level property patterns, numeric bounds, the G2 status wait cap and the B0 `basis` map's key and version constraints. It retains `basis` as an object, but serializes the B0 approval `scope` as `{}`. Some constraints nested in `items` survive, including the G2 read ID pattern and the claim's `additionalProperties: false`. |
| `langchain-google-genai` 4.5.0 and `google-genai` 3.3.0 | `generateContent` converts tool schemas to Google `functionDeclarations`. The default conversion sends the required B0 `basis` object as `STRING`. Guided B0 runs send it as an `OBJECT` with positive integer values. Both modes keep the approval scope alternatives and drop several other constraints, including the purchase quantity minimum, currency pattern, report extra-field rule and G2 status wait cap. |
| `langchain-openai` 1.8.0 and `openai` 3.51.0 | Both GPT-6 model IDs use `/v1/responses` with tools. The wire preserves the inspected patterns, numeric bounds, both approval scope alternatives, `basis` map constraints and the 60,000 ms G2 status wait cap. |
| `langchain-anthropic` 1.7.10 and `anthropic` 2.8.0 | `/v1/messages` carries `input_schema` with the inspected patterns, numeric bounds, both approval scope alternatives, `basis` map constraints and the 60,000 ms G2 status wait cap. |

The B0 tools start from Pydantic models. `langchain-core` 1.8.0 creates a subset model for the tool call and drops the outer `additionalProperties: false` before provider conversion. OpenAI and Anthropic preserve that flag on the G2 tools, which start from the MCP server's JSON Schema, and within nested B0 report claims. Those payloads still rely on FiveFold to validate actual arguments and evidence.

The opt-in descriptions survive SDK serialization. They tell the model to read the quote and budget, pass the B0 approval and basis or the G2 read IDs, check uncertain actions and supply real effect IDs for completed claims. The guided Google path corrects `basis` in the SDK declaration and leaves fact-key pattern validation to FiveFold. Google requests still record hashes from the original tool definitions. The captured Google tool payloads fit within the canonical tool bytes used by the existing study reservation estimate.

The regression observes provider-facing JSON and hashes. Model compliance, hosted acceptance and the prompts rendered by Ollama require separate evidence. See [ADR 0027](adr/0027-external-evaluation-protocol.md) for study controls.

## Checked source

The exact versions are in [uv.lock](../uv.lock). Paths below are relative to the installed `site-packages` directory.

- `langchain_core/tools/base.py` and `langchain_core/utils/pydantic.py` build `BaseTool.tool_call_schema` and `_create_subset_model_v2`. `langchain_core/utils/function_calling.py` supplies `convert_to_openai_tool`.
- `langchain_ollama/chat_models.py` binds the tools and builds chat arguments. `ollama/_client.py` serializes `AsyncClient.chat`, and `ollama/_types.py` defines `Tool.Function.Parameters.Property` and `ChatRequest`.
- `langchain_google_genai/chat_models.py` supplies `bind_tools`, `_format_tools` and `_prepare_request`. Its `_function_utils.py` implements `convert_to_genai_function_declarations` and converts an object without named properties or `additionalProperties` to `STRING`. The guided binding passes native `Tool` objects to `_format_tools`. Their nested `Schema` accepts `Type.OBJECT` and `additional_properties` in `google/genai/types.py`. `google/genai/models.py` and `google/genai/_api_client.py` build and send the Gemini request.
- `langchain_openai/chat_models/base.py` supplies `bind_tools`, `_use_responses_api` and `_construct_responses_api_payload`. `openai/resources/responses/responses.py` constructs the SDK request.
- `langchain_anthropic/chat_models.py` supplies `bind_tools`, `_get_request_payload` and `_acreate`. `anthropic/resources/messages/messages.py` constructs the SDK request.
- `httpx/_client.py` (0.28.1) and `httpx2/_client.py` (2.16.0) supply the intercepted `AsyncClient.send` method.

```sh
uv run --locked pytest -q tests/unit/test_provider_tool_schemas.py
```

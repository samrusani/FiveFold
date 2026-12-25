# Metering proxy

A recording and metering proxy for the external agent SDKs of record 0027, Part 1. Each driver (OpenAI Agents SDK, Google ADK through LiteLLM, CrewAI) points its OpenAI base URL here. The proxy holds the provider key, so the drivers hold none. It records every request and answer, enforces the spend caps, and forwards each run to one configured backend. It chooses no model, so it is not a model router.

It is its own project: `pyproject.toml` here, with FiveFold depended on by path. It changes nothing in the core package except one small public function, `fivefold.agents.scripted.replay_calls`.

## Run it

```
cd experiments/external-agents/proxy
uv sync --frozen
uv run --frozen python -m metering_proxy --run-id RUN --record-dir DIR --backend BACKEND [options]
uv run --frozen pytest          # no network, no provider
```

One process serves one run with one backend. It listens on `127.0.0.1:8765` unless `--host` and `--port` say otherwise. The record goes to `DIR/RUN.jsonl`. The proxy refuses to start if that file exists.

| Backend | Options | Notes |
| --- | --- | --- |
| `provider` | `--upstream-url URL --api-key-env VAR --budget FILE` | A paid API. The key is read from the environment variable `VAR` when the proxy starts. A budget file is required: without one the proxy refuses to start. |
| `local` | `--upstream-url URL [--api-key-env VAR] [--budget FILE]` | A local OpenAI-compatible server, such as Ollama (`http://localhost:11434/v1`). No budget needed: spend is 0 USD. Give a budget file to meter it anyway. |
| `scripted` | `--scenario FILE --configuration B0\|G1\|G2 [--rank N]` | FiveFold's scripted policy behind the API, for preflights. Forwards nothing and spends nothing. |

Other options: `--timeout-s` (upstream timeout, default 600), `--host`, `--port`. Exit code 2 and one line on stderr for a refused configuration.

## What a driver does

- Base URL: `http://HOST:PORT/episodes/EPISODE/v1`. The episode id is 1 to 128 characters of `A-Za-z0-9._:-`. Use one per episode: the per-episode cap counts per id. The header `X-Fivefold-Episode: EPISODE` with base URL `http://HOST:PORT/v1` works too. A budgeted run refuses a call with no episode (400).
- API key: any non-empty string. The proxy ignores it and sends its own upstream.
- The proxy accepts `POST .../chat/completions` and `POST .../responses`. For GPT-6.1 Sol all three drivers use Responses, including Google ADK through LiteLLM. Also available are `GET /healthz` (`{"status": "ok"}`) and `GET /status` (run id, backend, call count, meter).
- Non-streaming only. `stream: true` gets 400 `fivefold_streaming_unsupported`. Turn tracing and telemetry that call a provider off (the Agents SDK's tracing uploads to OpenAI).
- Send the whole conversation each time. `previous_response_id` and `conversation` are refused by the scripted backend, and a forwarded one works only if the upstream supports it.
- Do not retry a 402, 403 or 422: the proxy answered on purpose.

## Budget file

YAML, read with PyYAML's safe loader. Unknown fields are refused.

```yaml
amendment:                  # the dated amendment to record 0027 that set the budget
  record: "0027"            # must be "0027"
  date: 2026-12-01
prices: ../../../prices/api-2026-12-01.yaml   # FiveFold's price file; path relative to this file
price_provider: openai      # the provider key in the price file; default openai
episode_cap_usd: 0.50       # above 0
run_cap_usd: 30             # above 0
max_output_tokens: 4096     # the most output tokens any call may be allowed
request_bytes_per_token: 2  # optional, default 2: input tokens are estimated as bytes / this
```

The price file is read with `fivefold.domain.prices.load_price_file`. The proxy looks the request's `model` up under `price_provider`. A model with no price is refused (403 `fivefold_model_unpriced`).

### How the caps fail closed

1. **Output limit.** The request's output limit (`max_completion_tokens` and `max_tokens` for chat, `max_output_tokens` for responses) is lowered to `max_output_tokens`, or set to it when absent. This is the only change made to a forwarded body. The record notes it.
2. **Before a call.** The worst case is the estimated input tokens at the input price plus the output limit at the output price. It is held against the episode and the run. A call whose spend plus holds plus worst case would pass either cap is refused (402 `fivefold_episode_cap` or `fivefold_run_cap`) and not forwarded. Calls in flight together hold their worst cases together.
3. **After a call.** The held amount is replaced with a charge based on the answer's usage (`prompt_tokens` and `completion_tokens`, or `input_tokens` and `output_tokens`). The proxy uses the flat input rate even when the file lists cache rates. Reconcile cache usage separately before reporting costs.
4. **Unknown spend.** An answer without usage, any non-2xx upstream answer, and a call that fails or times out make the spend unknown. After that the whole run forwards nothing more (402 `fivefold_spend_unknown`), for every episode. A model priced at 0 USD never makes spend unknown. This is FiveFold's live adapter's rule (`fivefold.agents.live`).

The input estimate is a floor on conservatism, not a proof. If billed cost passes a cap anyway, the call record has `cap_passed` and later calls in that scope are refused.

## Recording format

`DIR/RUN.jsonl`, one JSON object per line, flushed per line. Digest means the SHA-256, lowercase hex, of the canonical JSON: UTF-8, keys sorted, no spaces, non-ASCII kept (`metering_proxy.digest.digest_json`). Costs are exact decimal strings in USD.

Line 1, the run record:

```json
{"type": "run", "schema": 1, "run_id": "RUN",
 "backend": {"kind": "provider|local", "upstream_url": "..."},
 "budget": {"amendment_record": "0027", "amendment_date": "2026-12-01", "budget_sha256": "...",
            "prices_sha256": "...", "price_date": "...", "price_provider": "openai",
            "episode_cap_usd": "0.50", "run_cap_usd": "30", "max_output_tokens": 4096,
            "request_bytes_per_token": 2}}
```

A scripted run has `"backend": {"kind": "scripted", "scenario", "scenario_sha256", "configuration", "mode", "rank"}`. `budget` is null without a budget file. The API key is never written.

Every later line is a call record, in the order calls end:

| Field | Meaning |
| --- | --- |
| `type`, `seq` | `"call"`, and the call's number from 1 |
| `endpoint` | `/v1/chat/completions` or `/v1/responses` |
| `episode` | the episode id (`default` when none and no budget) |
| `model` | the request's model, or null |
| `request`, `request_sha256` | the parsed request body and its digest (null body and a digest of the raw bytes if it was not a JSON object) |
| `request_bytes` | length of the raw body |
| `forwarded_request_sha256` | present only if the proxy changed the output limit |
| `outcome` | `scripted`, `forwarded`, `upstream_error` (provider's error passed on) or `refused` |
| `refusal` | the refusal code, when `outcome` is `refused` |
| `status` | the HTTP status returned to the SDK |
| `response`, `response_sha256` | the body returned, and its digest |
| `usage` | `{"input_tokens", "output_tokens"}` as billed, or null if the answer gave none; absent on a refusal |
| `cost_usd` | cost of this call, or null if unknown; `"0"` for scripted and unmetered local calls |
| `worst_case_usd` | the held worst case (budgeted calls) |
| `run_spent_usd`, `episode_spent_usd` | the meter after the call (budgeted runs) |
| `cap_passed` | `episode` or `run`, if billed cost passed that cap |
| `spend_unknown` | why spend became unknown, if this call did it |
| `wall_ms` | wall milliseconds from request read to answer, a metric only (0009) |

Refusal codes: `fivefold_streaming_unsupported`, `invalid_request`, `fivefold_episode_missing`, `fivefold_episode_invalid` (400); `fivefold_model_unpriced` (403); `fivefold_episode_cap`, `fivefold_run_cap`, `fivefold_spend_unknown` (402); `fivefold_script_mismatch` (422); `unsupported_state` (400, scripted); `fivefold_upstream_failed`, `fivefold_upstream_invalid` (502). Errors use the OpenAI shape: `{"error": {"message", "type": "fivefold_proxy_error", "code"}}`.

## The scripted backend

On each request it rebuilds `scripted_policy` for the scenario, mode (B0 is the baseline mode, G1 and G2 the gateway mode) and rank, feeds it the tool results in the conversation with `replay_calls` (the logic of the in-process `ScriptedModel`), and answers with the next call, or with the message `Done.` once the policy ends. It keeps no state, so it serves any number of episodes.

- Tool call ids are `call-0001`, `call-0002`, ... as in-process. A driver must send each result back with the id it was given: a mismatch is 422 `fivefold_script_mismatch`. The tool name is checked against the assistant's call.
- The policy's calls do not depend on the tools the request offers. The drivers' preflight shows whether they accept the calls.
- Ids and timestamps derive from the request's digest, so the same request gets the same answer. Usage is 0 tokens.
- It answers one tool call per request.

## Limits

- No streaming. Checked in the wheels from PyPI on 28 Nov 2026 (read, not run): openai-agents 0.26.0 calls the Responses API with `stream=False` in `Runner.run`; google-adk 2.15.1 defaults `RunConfig.streaming_mode` to `NONE` and `generate_content_async(stream=False)`; crewai 1.15.45 has `stream: bool = False`. Not checked: LiteLLM's own defaults, what each SDK sends beyond the fields above, and any run of the SDKs.
- A restarted proxy refuses its old record file, so a new run id is needed and its per-run cap starts at 0 USD. The orchestrator carries the earlier spend.
- The proxy reads the upstream answer whole. A reasoning model's hidden tokens are in `usage` as the provider reports them.

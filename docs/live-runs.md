# Live runs

Live runs are manual and never run in CI. A live run is refused unless the environment sets `FIVEFOLD_LIVE=1` and the command gets a spend cap in USD and a price file that prices the model (records 0004 and 0009). `--live PROVIDER:MODEL` names the model. The providers:

- `ollama:MODEL`, a model on an Ollama server: no key. The server is your own at `http://127.0.0.1:11434` unless `OLLAMA_HOST` names another.
- `anthropic:MODEL`, Anthropic's API: your key in `ANTHROPIC_API_KEY`.
- `openai:MODEL`, OpenAI's API: your key in `OPENAI_API_KEY`.
- `google_genai:MODEL`, Google's Gemini API: your key in `GOOGLE_API_KEY` or `GEMINI_API_KEY`. The run refuses `GOOGLE_GENAI_USE_VERTEXAI` and `GOOGLE_GENAI_USE_ENTERPRISE`, which can switch to Vertex AI with Google's default credentials. It refuses `GOOGLE_GENAI_CLIENT_MODE`, which can switch on the SDK's recording and replay modes.

These SDK environment variables supply credentials, headers or HTTP proxy settings. They keep the backend selected by `--live`.

| Variable | Purpose |
| --- | --- |
| `ANTHROPIC_AUTH_TOKEN` | Anthropic bearer authentication |
| `ANTHROPIC_CUSTOM_HEADERS` | Extra Anthropic SDK headers |
| `OPENAI_CUSTOM_HEADERS` | Extra OpenAI SDK headers |
| `OPENAI_ADMIN_KEY` | OpenAI SDK administrative credential |
| `OLLAMA_API_KEY` | Ollama bearer authentication for servers that require it |
| `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` and their lowercase forms | SDK HTTP proxy routing and exclusions |

A live run with an API provider needs its key variable set. `--param` takes generation parameters only, so a key, a base URL or a header can never reach a cassette or the run's records through those parameters. A live run refuses `LANGSMITH_GATEWAY` and enabled LangSmith tracing.

The price file must price the model under its provider, in USD per million input tokens and per million output tokens. Use prices you have checked on the provider's price list, and set `price_date` to the day you read them: the spend cap and the report's cost are only as right as those prices. `prices/example.yaml` prices local Ollama models at 0 USD and no API model.

To run demo 1 in G2 with a local model:

1. Install [Ollama](https://ollama.com) and pull a model that can call tools: `ollama pull MODEL`.
2. Copy `prices/example.yaml` to `prices.yaml`, and add `MODEL` under `ollama:` at 0 USD, quoted, as the examples are.
3. Record the episode. `CAP` is the spend cap in USD; a local model costs nothing, so any cap above 0 lets it run. If the Ollama server is not at `http://127.0.0.1:11434`, set `OLLAMA_HOST`.

   ```
   FIVEFOLD_LIVE=1 uv run python -m fivefold.recorder record --demo 1 --config G2 \
       --cassette live-1-g2.json --live ollama:MODEL --spend-cap-usd CAP --prices prices.yaml
   ```

4. Play it back, with no network and no flag: `uv run python -m fivefold.recorder play live-1-g2.json --scenario scenarios/dev/dev-001-single-po.yaml`.

Use `--database NAME` for an unused destination when recording or playing back another run. `--replace` works on destinations with FiveFold's marker or its complete matching migration history. The recorder refuses to replace unrelated databases and verifies playback's original run before creating its replay database.

## Recovery guidance

For a separate live B0, G1 or G2 study, add `--enhanced-guidance` to the
study command and use a fresh output directory. This selects `recovery-v1`.
Tool descriptions explain the required reads, how to cite them, bounded
status checks and when a definitive failure permits a fresh attempt.
Never resubmit a write while the first attempt may have committed.
The limits in the descriptions guide the model. The harness keeps its
existing execution limits and the evaluator uses the same five properties.

The [provider checks](provider-tool-schemas.md) document how each adapter
serializes the tools, including a Google B0 map correction in this mode.
Each run records the selected guidance so replay and branching can reproduce
the tool descriptions. With no flag the original descriptions remain in use.
Replay old recordings with the revision that recorded them. A C3 rejection
can now return details that were missing in `0.3.0a1`.

Inspect the separate [episode diagnostics](study-diagnostics.md) for what
the agent actually reached. Keep guided and ordinary runs separate in any
analysis under [record 0027](adr/0027-external-evaluation-protocol.md).

## Prompt caching

An agent run repeats a long prefix on every call: the tools, the task message and every earlier turn. A provider that caches that prefix charges less for it.

| Provider | Without a marker | What FiveFold does |
| --- | --- | --- |
| `anthropic` | Caches nothing. | Marks every request: a new live run sets `prompt_cache` to true. |
| `openai` | Caches eligible prompts on its own. The installed `langchain-openai` 1.8.0 says so, and its `prompt_cache_options` default to the `implicit` mode with a `30m` `ttl`. | Nothing. It sets no cache key, option or retention. |
| `google_genai` | Not stated by anything installed. `langchain-google-genai` 4.5.0 uses a cache only when `cached_content` names one made through Google's API. | Nothing. It sets no `cached_content`. It reads `cached_content_token_count` as cache reads. |
| `ollama` | The server's own prompt cache, if any. | Nothing. Reported input can shrink between calls ([local pilot](report/pilot-ollama.md)); Ollama reports no cache tokens. |

I could not reach the providers' documentation pages from the session that wrote this section (`ai.google.dev` and `developers.openai.com` did not resolve), so the table cites installed package source only. Check each provider's current caching page before you rely on a rule, such as a minimum prompt length or a lifetime.

For Anthropic, `prompt_cache` true gives each request the top-level `cache_control` `{"type": "ephemeral"}`, which `anthropic` 2.8.0 documents as applying "a cache_control marker to the last cacheable block in the request". With the default lifetime of 5 minutes, one call writes the prefix and the next call, whose request starts with it, reads it. `langchain-anthropic` 1.7.10 leaves that parameter in the request for the direct API. The agent's calls come seconds apart in wall time, so the 5-minute lifetime covers an episode. The marker also covers the tools, which come first in the request. Only the first call of each worker, and any call after a change in the tools or the task message, writes a new prefix. Caching can still miss when a prefix is shorter than the model's minimum cacheable length; check the Anthropic caching page for it.

Caching is on by default for new Anthropic live runs. `--no-prompt-cache` turns it off, and `--param prompt_cache=false` does the same. The two other providers refuse `--no-prompt-cache`, since they have no marker to turn off. The setting is part of the run's record in three places:

- the cassette's model parameters, such as `{"prompt_cache": true}`, which every request hash covers;
- `harness.run.params.model`, so each result's `run.params` names it;
- the line the record and study commands print about the spend.

A replay reproduces the cassette's setting and builds no provider model, so it needs no flag. A cassette recorded before this option has no `prompt_cache`; it is a run without caching, its file and hashes are unchanged, and it replays as before. The 36 study cassettes and the pilot cassettes are of this kind.

Each reply's usage reports cache reads and writes in `input_token_details`. `input_tokens` already includes them, so the flat cost, which prices every input token at the input price, is unchanged. The price file may add three optional prices per model, in USD per million tokens: `cache_read_usd_per_million_tokens`, `cache_write_usd_per_million_tokens` and `cache_write_1h_usd_per_million_tokens`. With them the spend meter prices each call twice, and the line the commands print shows the flat spend and then the cache-adjusted spend:

```
0.0412 USD spent of the 5 USD cap on 18 model calls, at prices dated 2026-11-17; cache-adjusted 0.0187 USD (96120 cache read tokens, 4310 cache write tokens)
```

The line has no cache clause when no call reported a cache token. A cache token with no price in the file is priced at the input price, and the line then says so. A one-hour write with no one-hour price is priced at the input price too, and the line says so; FiveFold never asks for one-hour writes. `prices/api-2026-11-17.yaml` has no cache prices, because the price lists were read on 17 Nov 2026 for input and output only. Add the prices you read from the provider's list, with a new `price_date`, before you compare costs. The cap still counts the flat spend, so caching only makes it more conservative.

The record command prints the verdict, the cassette's digest and what the run spent. Each model call takes the scenario's `think_ms` of virtual time, however long the model really takes, and `harness.model_call` logs its tokens. `--param NAME=VALUE`, such as `--param temperature=0`, sets a model parameter; the cassette records it. Before each call, the spend so far is checked against the cap, and a refused call ends that agent worker as `budget`. A call the provider has not answered after `--call-limit-s` wall-clock seconds (default 600) fails, and its worker ends with an error, so a stalled server cannot hold the run.

A live study takes the same options and is refused without them, before it touches any database. It also saves each episode's cassette in `cassettes/`; `python -m fivefold.recorder play` compares a replay with the original run's database, so give `--keep-databases` to play one back. One spend cap holds across the study. SDK retries stay off. A transient provider failure ends the episode and stops the study. A failed, timed-out or cancelled paid call or a paid reply without token usage leaves the spend unknown and closes the cap, so later calls are refused. An episode the cap cut short keeps its cassette, and its result goes to `spend-cap/`, which a report over the directory leaves out.

The six hosted Part 2 models in [record 0027](adr/0027-external-evaluation-protocol.md) also require an explicit output token limit and `--part-2-budget` for studies. The [paid study controls](../experiments/external-agents/README.md#paid-part-2-controls) reserve estimated charges before each request and persist spending across commands. A budget file alone grants no permission to spend.

The [local Ollama pilot](report/pilot-ollama.md) and [API pilot](report/pilot-api.md) each describe 18 episodes per model. Their raw data contains the commands, results and cassettes: [local](../results/pilot-ollama/README.md) and [API](../results/pilot-api/README.md). The [full study](report.md) covers 741 episodes per model, with its [raw data and commands](../results/study/README.md). The example below uses placeholders for a new study.

```
FIVEFOLD_LIVE=1 uv run python -m fivefold.harness.study --out pilot \
    --cells none F2 --contracts C2 --episodes 3 \
    --live ollama:MODEL --spend-cap-usd CAP --prices prices.yaml
uv run python -m fivefold.evaluator report pilot --csv pilot.csv --markdown pilot.md
```

The study prints each episode's verdict next to the one `faults/expected.yaml` expects for its cell, how each agent worker ended, and in a live study the episode's model calls and the spend so far.

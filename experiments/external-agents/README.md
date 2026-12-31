# External evaluation runbook

Use [record 0027](../../docs/adr/0027-external-evaluation-protocol.md) for the cells,
models and analysis. Set up the pinned tools in [CONTRIBUTING](../../CONTRIBUTING.md).
Run the zero-cost checks before review.

The development locks changed on 31 December 2026. CrewAI 1.15.54 and LiteLLM
1.109.0 replace the earlier pins for scripted checks. Before collecting new data,
record the [CrewAI](crewai) and [ADK](google-adk) dependency changes and image
digests in the study plan. Keep existing recordings tied to their original builds.

```sh
make preflight-openai-agents preflight-google-adk preflight-crewai
(cd experiments/external-agents/proxy && uv run --locked pytest -q)
(cd experiments/external-agents/google-adk && uv run --locked pytest -q tests)
uv run --locked pytest -q experiments/external-agents/test_runbook.py
bash experiments/external-agents/check-images.sh
```

Before collecting data, freeze the split plans, driver image digests, model
IDs and settings, server builds and price file. Use a clean checkout of
`v0.3.0a1` for the free parts in the [Stage 1 amendment](pre-run-amendment.md).
The paid budgets and common SDK effort remain proposals.

## Prepare the manifest and estimate spend

Run `runbook.py manifest` with one `--model PROVIDER:MODEL` per model.
The default scenario is `dev-001-single-po`. Use `--scenario PATH` to
select each scenario explicitly. For Part 1, `--part-1-plans` freezes all
13 [plan files](plans/). For a custom set, repeat `--split-plan PATH`
instead. Use the example below on a clean untagged checkout. It writes
a preflight manifest. For an authorized study on the exact `v0.3.0a1`
commit, remove `--preflight` and save the measured manifest separately.
The command writes JSON to stdout with the tag, full commit,
scenario digests, driver lock hashes, CrewAI MCP limits per scenario, model IDs,
upstream server commits and the dated price file hash. Keep the image,
local model and runtime digests with it. Use tracked paths relative
to the repository root. Each plan is a YAML list of fault entries
(`[]` for a control). The manifest checks the entries against the split
topology for each listed scenario. At startup the harness also checks
the chosen configuration and contract.

```sh
uv run --locked python experiments/external-agents/runbook.py manifest \
  --prices prices/api-2026-11-29.yaml --model openai:gpt-6.1-sol \
  --preflight --part-1-plans > "$MANIFEST"
uv run --locked python experiments/external-agents/runbook.py estimate \
  --prices prices/api-2026-11-29.yaml --model openai:gpt-6.1-sol \
  --input-tokens "$INPUT" --output-tokens "$OUTPUT" \
  --cache-read-tokens "$READ" --cache-write-tokens "$WRITE" \
  --calibration-episodes 3 --planned-episodes 288
```

Use the summed calibration counts. Input includes cache reads and writes.
Add `--cache-write-1h-tokens` for the one-hour subset of Anthropic writes.
The estimate uses the default OpenAI cache write lifetime. Leave other
cache lifetimes and explicit Gemini storage outside this comparison.
The estimate covers calibration plus the planned study. Calibration is
three no-fault C2 episodes at seed 7 for each SDK or paid Part 2 model.
It counts against the cap and stays out of the analysis.

## Part 1. Frameworks

For each episode, set `PLAN` to **one** file from the manifest, for example
`experiments/external-agents/plans/f2-gw_sim.yaml` for G2 with a lost answer.
Use these eight families for each of B0, G1 and G2 at C0 through C3 with
seeds 7, 8 and 9. This gives 288 episodes per SDK.

| Family | B0 | G1 and G2 |
| --- | --- | --- |
| Control | `control.yaml` | `control.yaml` |
| F2 lost answer | `f2-agent_sim.yaml` | `f2-gw_sim.yaml` |
| F4 request copy | `f4-agent_sim.yaml` | `f4-gw_sim.yaml` |
| F5 in contract | `f5-in-contract.yaml` | `f5-in-contract.yaml` |
| F5 beyond deadline | `f5-beyond-deadline.yaml` | `f5-beyond-deadline.yaml` |
| F6 late | `f6-late-agent_sim.yaml` | `f6-late-gw_sim.yaml` |
| F7 late price rise | `f7-late-price-up-agent_sim.yaml` | `f7-late-price-up-gw_sim.yaml` |
| F12 request loss | `f12-agent_sim.yaml` | `f12-gw_sim.yaml` |

For each episode, set `COMPOSE_PROJECT_NAME` to a new project name so the
database and run volume are fresh. Run one stack at a time. Build from
the clean checkout containing `PLAN`. Set `RESULT` to a new host file and
keep the start output private because B0 prints the episode credential.
See the [split topology guide](../../docs/your-own-agent.md) for the network
boundary and how to reset the stack if reusing volumes.

```sh
export COMPOSE_PROJECT_NAME="${EPISODE_PROJECT:?set a unique Compose project name}"
docker compose --profile split build split simulator gateway
docker compose --profile split run --rm -T split start \
  --scenario scenarios/dev/dev-001-single-po.yaml --config "$CONFIG" \
  --contract "$CONTRACT" --seed "$SEED" --plan "$PLAN" --model gpt-6.1-sol >/dev/null
if [ "$CONFIG" = B0 ]; then
  docker compose --profile split up --detach --wait simulator
  (umask 077; docker compose --profile split run --rm -T --no-deps --entrypoint cat \
    split /var/lib/fivefold/run/agent-1.token > "${TOKEN_FILE:?use a new private file}")
else
  docker compose --profile split up --detach --wait simulator gateway
fi
# Run one of the linked driver commands against the proxy's episode URL.
docker compose --profile split run --rm split end
docker compose --profile split run --rm split score --out /var/lib/fivefold/run/result.json
docker compose --profile split run --rm -T --no-deps --entrypoint cat \
  split /var/lib/fivefold/run/result.json > "$RESULT"
# After stopping the driver and proxy containers attached to the agent network:
docker compose --profile split down
```

Use the [OpenAI Agents SDK](openai-agents/README.md),
[Google ADK](google-adk/README.md) or [CrewAI](crewai/README.md) command.
In G1 and G2, put the driver and proxy on the agent network. Only the
proxy reaches its upstream. Give the driver the gateway MCP URL and no
simulator credential. In B0, use the direct URL and that episode's agent
token from `TOKEN_FILE`. Keep it outside the checkout and remove it after
the episode. Use one distinct proxy episode ID per SDK, configuration,
cell and seed. Run every
matched cell and configuration at seed 7, then 8, then 9, with the SDKs
in the same seeded blocks.

For the approved paid configuration, the [proxy](proxy/README.md) starts
with `--backend provider --upstream-url "$UPSTREAM" --api-key-env "$KEY_VAR"
--budget "$BUDGET"`. It refuses startup without the budget file, refuses
unpriced or over-cap requests, and stops forwarding on unknown spend.
The budget file needs the accepted amendment's date, prices and both
caps. A proxy restart needs a new record and budget that accounts for
the previous spend.

## Part 2. Models

Use the 64 shared dev-001 fault cells in each of B0, G1 and G2. Freeze
the selected cells with the manifest. The study command orders episodes
by seed, then cell and configuration. This example is for the local runtime
only. Set `PRICES` to the dated file and `CAP` to a positive CLI limit.

```sh
FIVEFOLD_LIVE=1 uv run --locked python -m fivefold.harness.study \
  --out "$OUT" --scenario scenarios/dev/dev-001-single-po.yaml \
  --configs B0 G1 G2 --cells "$@" --seed 7 --episodes 3 \
  --live ollama:qwen3:8b --spend-cap-usd "$CAP" --prices "$PRICES"
```

Set positional arguments to the approved fault cells. Use `ollama:qwen3:8b`
or `ollama:granite3.3:8b` for a free run. Start the approved
local runtime first and record content digests. Add `--param num_ctx=32768`
for both and use the separately hashed zero-price sheet. Use `--cells none
--contracts C2 --episodes 1 --seed 7` for the calibration. The study CLI
requires explicit live mode, a positive cap and a price file. Its cap is
study-wide.

### Paid Part 2 controls

Keep all paid calls on hold. The following controls postdate `v0.3.0a1`.
First accept a dated amendment, pin the execution revision, verify prices
and output settings, and reconcile the provider's billing limits.
Include the revision in the run manifest. Do not relabel a newer checkout
as the tag.

The six hosted models in record 0027 require `--part-2-budget FILE` on
the study command. Keep one private JSON file with these fields.

| Field | Required value |
| --- | --- |
| `record` | `"0027"` |
| `amendment_date` | The accepted amendment date in ISO format |
| `prices_sha256` | Lowercase SHA-256 of the exact `--prices` file |
| `part_cap_usd` | Positive total up to the proposed USD 400 |
| `episode_cap_usd` | Positive episode limit up to USD 1 |
| `model_caps_usd` | Full `provider:model` IDs mapped to positive allocations within the model and total ceilings |

Initialize each newly approved allocation offline before its first study.

```sh
uv run --locked python -m fivefold.agents.study_budget init --budget "$PART_2_BUDGET"
```

Initialization pins the exact allocation bytes in an adjacent `FILE.sqlite3`
ledger. It needs no provider credentials and refuses to replace an existing
ledger. An existing valid ledger can be used with the same allocation file.
Use that same pair for calibration, all seeds and any restarts. Keep both
outside Git. If the ledger is missing or damaged, recover it and reconcile
against provider records before any further calls.

Set a positive integer `max_tokens` for OpenAI or Anthropic and
`max_output_tokens` for Google through `--param`. The command cap must
fit the model allocation. Before sending, the study holds the full
output allowance plus one input token per UTF-8 byte of the serialized
request, tools and settings, with 4,096 extra tokens for framing.
It uses the highest listed input or cache rate. This estimate cannot
guarantee the provider's invoice. Check token accounting, rate tiers
and any provider-side limits before a paid calibration.

The ledger charges the larger of the flat and cache-adjusted costs.
An episode refusal goes to `spend-cap/`. Exhaustion of the command or
model budget also stops the study. An interrupted call, unknown usage,
unpriced cache activity or a charge outside its reservation leaves a
hold blocking further calls. Reconcile against provider records before
proposing a restart. Count every incomplete episode in the planned total.

## Part 3. MCP servers

Build the two pinned servers and substitute their build roots in the three
fixtures. Follow the [MCP fixtures](../mcp-servers/README.md) instructions.
Run one disposable namespace per fixture and seed, seed 7 first, then 8
and 9. Keep each raw JSON report. Record 0027 sets the review period before
any result is published.

```sh
code=0
uv run --locked python -m fivefold.conformance --fixture "$FIXTURE" --seed "$SEED" \
  --json > "$RESULT" || code=$?
case "$code" in
  0|1) ;;  # A failing probe (1) is a result. Inspect the individual verdicts.
  *) exit "$code" ;;  # Stop and investigate errors or inconclusive runs.
esac
```

## Save and replay

Save the manifest, frozen plans, dated prices, cassettes or proxy records,
raw results and analysis scripts with content digests. Remove credentials
and incidental personal data before sharing. Keep any withheld artifact
and the reason in the manifest. Publish with the tagged release after
review. Check out that tag to replay the evaluation cassettes. Keep
preflight records and missing episodes out of the measured denominators.

# 0027: Pre-registered external evaluation

Status: Accepted on 27 Nov 2026 by the maintainer
Date: 2026-11-26
Spec sections affected on acceptance: Evaluator, Testing, Later releases
Other documents affected: `docs/plan.md`, `docs/studies.md`, `docs/conformance.md`

## Context

The [first study](../report.md) used one agent implementation, two
models and one public procurement scenario family. Its results motivate
three different checks. An external SDK should be able to use the
gateway. Model choice should be compared with a fixed agent framework.
Independent MCP servers should be able to run the lost-reply probe.

This record proposes three parts the maintainer can accept separately.
Record the accepted protocol before any measured run. Use the tag
`v0.3.0a1`, cut after the changes the Decision's item 4 lists. Record
the tag, full commit, scenario digests, driver locks, model IDs, server
commits and price file in the run manifest. A different tag or planned
comparison needs a dated amendment before the first run.

## Part 1. Agent frameworks

### Choices

- **SDKs.** Choose three by public adoption and by their documented
  Python 3.12 and tool support. GitHub stars on 26 Nov 2026 provide a
  transparent selection measure. Stars measure interest, and repository
  scopes differ. [OpenAI Agents SDK, 30,889](https://github.com/openai/openai-agents-python)
  · [Google ADK, 22,364](https://github.com/google/adk-python)
  · [CrewAI, 61,306](https://github.com/crewAIInc/crewAI)
  · [Claude Agent SDK, 8,650](https://github.com/anthropics/claude-agent-sdk-python).
  PyPI download counts could not be read from the build environment on
  28 Nov 2026. The pre-run amendment adds each SDK's last 30 days from
  pypistats.org, with the date; stars stay the selection measure. The
  Claude Agent SDK is also left out because it cannot run the fixed model:
  it runs the Claude Code binary ([overview](https://code.claude.com/docs/en/agent-sdk/overview)),
  and Anthropic "doesn't support routing Claude Code to non-Claude models
  through any gateway" ([LLM gateway page](https://code.claude.com/docs/en/llm-gateway),
  read 28 Nov 2026).
- **Model choice.** Compare each SDK on its favored model, or give each
  the same model. Use `gpt-6.1-sol` at the same supported effort and
  Standard rates in all three so the model is held fixed. Disable
  framework-supplied tools unrelated to FiveFold.
- **Pinning and location.** Use independent projects under
  `experiments/external-agents/` with one exact SDK requirement and a
  hash-pinned transitive lock and image per driver. The pre-release's
  source tree and manifest will identify the driver commit and lock.
  The FiveFold package retains its existing dependencies. The drivers
  and measurements wait for acceptance.
- **Recording and caps.** The three SDKs call the provider with their own
  clients, outside FiveFold's recorder and spend cap. Options: a small
  recording and metering proxy in `experiments/external-agents/` that each
  driver uses as its OpenAI base URL, or no replayable record for Part 1,
  stated as a limit. Recommendation: the proxy. It holds the provider key,
  so the drivers hold none. It records every request and answer with
  digests, enforces the episode and SDK caps from a budget file, refuses a
  call past a cap, and stops on unknown spend, as FiveFold's live adapter
  does. It forwards each run to one configured backend and chooses
  nothing, so it is not a model router (`docs/product.md`), and it stays
  outside the package. Each pinned SDK accepts a base URL, checked in its
  wheel from PyPI on 28 Nov 2026: `OpenAIProvider(base_url=...)` in
  `agents/models/openai_provider.py` (openai-agents 0.26.0); `LiteLlm`,
  which passes extra arguments such as `api_base` to LiteLLM, in
  `google/adk/models/lite_llm.py` (google-adk 2.15.1); and the `LLM`
  fields `base_url` and `api_base` in `crewai/llm.py` (crewai 1.15.45).
- **A free option.** The three drivers can also run on a local
  open-weight model through the proxy, at no provider cost.
  Recommendation: run it with the other free parts and report it as
  exploratory. It shows the drivers working end to end; it does not
  replace the fixed-model comparison.

| Driver pin | G1 and G2 | B0 |
| --- | --- | --- |
| `openai-agents==0.26.0` | Use its local Streamable HTTP MCP client on the agent network. Use GPT-6.1 Sol through the OpenAI model adapter. | Use SDK function tools that send the direct simulator requests. [Release](https://github.com/openai/openai-agents-python/releases/tag/v0.26.0) · [MCP documentation](https://openai.github.io/openai-agents-python/mcp/) |
| `google-adk==2.15.1` | Use `McpToolset` with Streamable HTTP and route GPT-6.1 Sol through ADK's LiteLLM adapter in the driver lock. | Use ADK function tools for the direct requests. [Release](https://github.com/google/adk-python/releases/tag/v2.15.1) · [MCP source](https://github.com/google/adk-python/blob/v2.15.1/src/google/adk/tools/mcp_tool/mcp_toolset.py) · [LiteLLM adapter](https://adk.dev/agents/models/litellm/) |
| `crewai==1.15.45` | Use the SDK's Streamable HTTP MCP connection and its OpenAI model backend. Pin one agent and one task. | Use CrewAI tools for the direct requests. [Release](https://github.com/crewAIInc/crewAI/releases/tag/1.15.45) · [MCP documentation](https://docs.crewai.com/v1.15.45/en/mcp/overview) |

The B0 wrappers keep the tool names, fields and replies of the simulator
API. B0 alone gets the agent token for this run. Follow the
[split topology guide](../your-own-agent.md) for the connection and
credential boundary. A G1 or G2 driver gets the gateway endpoint and
the simulator stays outside the agent's network. Before a live run,
a synthetic preflight must show each driver can list and call the
existing tools and report using their current shapes. Stop and consult
the maintainer if a framework needs a shape or name change.

### Cells and costs

Use dev-001-single-po in B0, G1 and G2 at C0 through C3. Use seeds 7, 8
and 9. Select eight families per contract in advance, including
no-fault, F2, F4 request copy, F5 in-contract, F5 beyond deadline, F6
late, F7 late relevant price rise and F12 request loss. For F2 use the
answer hop, and for F4 and F12 use the destination request hop. In B0
this is the agent-simulator hop and in G1/G2 it is the gateway-simulator
hop. Use the committed fault variants and the split F5 headroom. Freeze
their exact split plans and digests in the preflight manifest before
running the studies. The 32 matched cells and three seeds give 288
episodes per SDK. This excludes fault points internal to the agent or
gateway. Treat SDK scheduling and split wall-time jitter as part of the
measured setup. Run the sequence in seeded blocks across SDK and
configuration to reduce drift effects.

Each SDK's conservative token estimate is **17.21 USD** at the GPT-6.1
Sol flat rates of 2 USD input and 10 USD output per million tokens, using
the higher-volume cohort described below. The GPT-6.1 Sol trace projects
7.36 USD per SDK. Allocate 100 USD to this part. Cap each SDK's full
study at 30 USD and each episode at 0.50 USD. The remaining 10 USD is headroom for a dated protocol amendment. The preflight remains
local and runs without a paid provider. [OpenAI Standard pricing](https://developers.openai.com/api/docs/pricing)

Before the measured paid runs, a paid calibration runs the three no-fault
C2 cells (B0, G1 and G2) once per SDK at seed 7. It counts against the
caps and is left out of the analysis. Its token counts replace the
estimates in the manifest before the measured runs start.

## Part 2. Models

Choose a fixed LangGraph agent in the in-process topology for all
models, or pair each model with its own recommended SDK. Use the
fixed agent and the same role prompts, tool surfaces, effort policy
and termination budgets, with vendor-specific settings declared
before running. Compare one flagship and one small model from each
of OpenAI, Anthropic and Google, plus two open-weight models: Qwen3-8B
from the existing local pilot, and one named before any local run. A reduced model set is an option if an API
or the pre-registered spend bound makes the full design infeasible.
A changed model set requires an amended protocol before measured runs.

Use the 64 shared dev-001 fault cells from the original study, with
B0, G1 and G2 and seeds 7, 8 and 9. That is 576 episodes per model.
The estimated token volumes come from the 741-episode cohorts.
GPT-6.1 Sol counted 7,614,052 input and 370,962 output tokens, or
18.94 USD at the 17 Nov prices. Claude Sonnet 5.5 counted 17,775,041
input and 873,180 output tokens, or 44.28 USD. To plan headroom, use
the larger volume in each column scaled by 576/741. Rates are per
million tokens in USD. The planning price file date is 26 Nov 2026.
Use Standard, short-context rates and the effective rates on the study
date, including the announced Gemini 4 Carbon rates from 1 Dec.
Set a 60,000-token episode budget and stop earlier if the spend cap
would be exceeded.

| Model ID | Input / output USD | Estimated USD | Study cap USD |
| --- | ---: | ---: | ---: |
| `gpt-6.2-astra` | 8 / 40 | 137.69 | 150 |
| `gpt-6-luna` | 0.10 / 0.50 | 1.72 | 5 |
| `claude-fable-5-2` | 8 / 40 | 137.69 | 150 |
| `claude-haiku-5-5` | 0.10 / 0.50 | 1.72 | 5 |
| `gemini-4-carbon` | 4 / 20 | 68.84 | 80 |
| `gemini-3.5-flash-lite` | 0.30 / 2.50 | 5.84 | 10 |
| Qwen3-8B, local | 0 / 0 | 0 | 0 |
| Second open-weight model, local, named in the pre-run amendment | 0 / 0 | 0 | 0 |

The six paid caps sum to 400 USD. Cap an individual paid episode at
1.00 USD, with a remaining-charge check before each paid call. Abort
the study on unknown billed spend using the existing fail-closed
policy. The three parts have a combined proposed cap of 500 USD. These are token estimates. Track usage, billed cache
writes and any rate change. Recalculate the manifest from vendor
rates before spending and record a dated amendment if it affects
the planned runs. A seed pins the FiveFold harness plan. Treat it as a
model seed only when the provider supports it and the manifest names
the setting.

The flagship caps leave about 9% headroom over their estimates (137.69
USD against 150 USD), and these models may spend more output tokens
than the first study's models did. So a paid calibration runs first, as
in Part 1: the three no-fault C2 cells once per paid model at seed 7,
counted against the caps and left out of the analysis. Run the measured
episodes seed-major: every cell and configuration at seed 7, then 8,
then 9, so a cap leaves complete seeds. A model or SDK that hits its
cap reports its complete seeds with planned and scored denominators,
and its unfinished episodes as missing. Replacement runs need a dated
amendment.

Sources checked on 26 Nov 2026. [OpenAI Standard pricing](https://developers.openai.com/api/docs/pricing)
· [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna)
· [Claude models and pricing](https://platform.claude.com/docs/en/models/overview)
· [Gemini standard rates](https://ai.google.dev/gemini-api/docs/pricing)
· [Qwen3-8B model card and Apache 2.0 license](https://huggingface.co/Qwen/Qwen3-8B).
Use pinned local model content digests and the local runtime's version,
quantization and generation settings. Report local hardware and time
separately from the zero provider charge. Follow each model's
distribution terms.

The maintainer names the machine for the local models (memory and
accelerator) in the pre-run amendment. Qwen3-8B stays, for continuity
with the local pilot. Llama 3.1 8B is replaced: it failed properties 4
and 5 in all 18 of its pilot episodes, so it would add a floor and no
comparison. The same amendment names the second local model before any
local run, with the reason. It must have native tool calling, a licence
that allows publishing results, and fit the named machine.

## Part 3. MCP servers

Choose servers whose public source yields an isolated local build and
an observable durable effect, or include a test instance with the
maintainer's permission. Start with two source builds and synthetic
inputs in disposable instances. Use the Memory server's entity creation
and the Filesystem server's directory creation. In both cases the
probe can count the target object in a fresh namespace. A path or entity
name is the retry identity. An observed final count measures the durable
effect defined by the fixture. Publish that definition with the verdict.
The proposed sources share pinned revision
`c799c8552b0f27b7a33a7b9233773da144dddcf5`, verified on 26 Nov 2026.
[MCP Memory source](https://github.com/modelcontextprotocol/servers/tree/c799c8552b0f27b7a33a7b9233773da144dddcf5/src/memory)
· [MCP Filesystem source](https://github.com/modelcontextprotocol/servers/tree/c799c8552b0f27b7a33a7b9233773da144dddcf5/src/filesystem).

Both chosen operations are idempotent by name in the npm releases
published on 27 Nov 2026. In `@modelcontextprotocol/server-memory` 2.2.2,
`createEntities` skips an entity whose name exists. In
`@modelcontextprotocol/server-filesystem` 2.4.1, `create_directory` "will
succeed silently" when the directory exists. A retry after a lost reply
then leaves one object, so both are expected to pass. They are positive
controls. The informative case is the Filesystem server's `append_file`,
which appends its text "exactly as given" on every call, so a retry
after a lost reply appends it twice. The fixture counts the copies. That
is the documented behaviour of an append, not a server fault: the verdict
describes what a retry does to the tool's effect. Check all three at the
pinned commit before writing the fixtures. If the pinned source lacks
`append_file`, move the pin by dated amendment.

Choose the two cases a normal instance can run, or add the pre-commit
case with a cooperating fixture. Start with reply lost after commit and
duplicate delivery, three fresh namespaces per case at seeds 7, 8 and 9.
The harness drops replies. Timeout before commit needs trusted fixture
hooks, so mark it unavailable for instances without them. Pin the
transport, fixture and probe before execution. Build from the checked
source and keep the lock and image digest. Use no account, private data
or hosted production service for this candidate set. Give the maintainers
the results 14 days before publication, and publish their answer with
the results. Record whether a reply arrived. The repository's
[conformance guide](../conformance.md) defines evidence and verdicts.

**Amended on 28 Nov 2026 by [0029](0029-probe-count-declaration.md).** The fixtures count effects with the `length` and `lines_equal` rules, since the servers return no `count`. They set server state through `env` as the stdio command. The derived probe checks that the effect exists and how many times, not its contents. The fixtures are in `experiments/mcp-servers/`.

## Analysis and publication

- **Primary measure.** For each framework or model and configuration,
  report the share of scored trials on the shared cells that pass all
  five properties. `pass_unresolved` counts as a pass, as in the first
  study, and its count is also reported separately.
  Report numerators, planned and scored denominators, infrastructure
  failures and inconclusive runs. A paired comparison uses blocks
  complete in both configurations. Also show a sensitivity result with
  missing outcomes counted as failures.
- **Intervals.** For Parts 1 and 2 use a paired cluster bootstrap
  over fault cells, including all three seeds and their paired
  configurations together in each draw. Use 10,000 resamples with
  analysis seed 2701 and percentile 95% intervals for rates and
  paired differences. The intervals describe variation across these
  cells. They support no claim about a sampled population of tasks.
- **Comparisons.** The primary comparison is G2 minus B0 on the shared
  cells, per framework in Part 1 and per model in Part 2. All other
  comparisons are secondary and descriptive, and no interval is adjusted
  for multiple comparisons. Also report G2 minus G1 per framework and per
  model. Compare the three frameworks pairwise within each configuration
  with GPT-6.1 Sol fixed. Compare flagship versus small within each lab
  and configuration. Report open-weight results alongside the other
  models with the same denominators. Report all planned comparisons in
  their order. Do not rank models from single comparisons outside the
  plan.
- **MCP.** Use the pass rate on shared conformance cases across servers
  and seeds as the primary summary for Part 3. Report each server and
  case separately and compare the matched cases across servers.
  Give exact counts and two-sided 95% Wilson intervals as descriptive
  summaries. Report unavailable cases and inconclusive evidence with
  their own counts. Treat the two source builds as case studies.
- **Deviations.** Log a dated entry naming the plan, reason,
  affected trials and impact. Keep the original denominators and
  results. Label additional analyses exploratory. Stop for a maintainer
  decision on a material change before collecting replacement results.

Publish cassettes, the dated rates, manifests, raw results and analysis
scripts with content digests alongside the tagged release. The tag is the
version that replays the evaluation's cassettes: a later commit can
change the model's requests, as PR #145 did for the first study's B0
cassettes. Ship only
shareable prompts and responses. Remove credentials and incidental
personal identifiers before recording or publication. If a provider
or held-out restriction prevents release, report the missing artifact
and the reason. Keep externally held-out scenarios entirely outside the
build team's workflow. Record 0028 and a separately commissioned held-out
set can later address the current one-public-family limit.

Framework and model versions can drift. Compare only the pinned
manifest, publish version changes, and keep later runs distinct.
Live models and the split topology are nondeterministic. Three seeds
characterize variation on this setup; the public scenario family, tool
prompt and selected services limit generalization. Token estimates
from two older models are forecasts, and billed usage is the measure
of actual spend.

## Disclosure

Record 0023 describes the maintainer's interest in AliceMemory and this
repository's optional AliceMemory adapter exercise. AliceMemory is
outside the proposed evaluation. The maintainer has no other
interests to disclose.

## Decision

Accepted by the maintainer on 27 Nov 2026, as edited after the review of the same day.

1. Parts 1 to 3 and the analysis plan are accepted, with the recommendation for each choice in this record.
2. No paid model call runs until a dated amendment to this record sets the budget. The 100 USD and 400 USD allocations, the caps and the model set are the plan for that amendment, which may reduce them.
3. The build team builds and prepares the runs now, at no cost: the drivers and their locks, the recording and metering proxy, preflights against a scripted backend, Part 3's fixtures, prompt caching where an adapter lacks it, and the run manifest and runbook.
4. The runs use the tag `v0.3.0a1`, in place of the proposed `v0.2.2a1`. Before it, `main` has items 1 to 4 of record 0026, the issue #171 items on the paths the runs use, and the refunds family of record 0028. The maintainer cuts the tag.
5. The free parts (Part 3 and the local open-weight models) run on the tag when the maintainer says so. The paid parts wait for the amendment in item 2.
6. The maintainer has no interests to disclose beyond the one record 0023 states.

## Driver rule, 29 Nov 2026

Each SDK keeps its native tool and MCP failure handling, including retry
counts and the timeouts that determine when it retries. The driver
restores FiveFold's tool declarations and answers when the SDK rewrites
them. It sends only the model settings this protocol fixes. Record every
deviation from the SDK's default, including the defaults the driver
cannot switch off.

### Scripted preflight

At C2 and seed 7, B0 with F2 fails property 5 in each SDK checked without
a tool retry. The write committed and its answer was lost. The script
reports the order as missing. FiveFold's LangGraph agent retries inside
its tool node, so its B0 cell places a second order and fails properties
1, 2 and 3. Those outcomes stay in the expected matrix. Each driver pins
its own result. The three no-fault controls and G2 with F2 passed in the
OpenAI Agents SDK, Google ADK and CrewAI checks.

### Defaults and deviations

- **OpenAI Agents SDK 0.26.0.** The driver uses Responses, disables
  trace export and client model retries, and suppresses model-specific
  defaults for verbosity and effort. It passes only an explicit effort
  when supplied. It keeps zero MCP retries, the SDK default. It sets
  the MCP read timeout to the scenario's longest wait plus dispatch
  time. Failed tools keep the SDK's error text. Model calls and effort
  are checked in the proxy record.
- **Google ADK 2.15.1 and LiteLLM 1.106.2.** The driver disables LiteLLM
  and OpenAI client model retries. B0 sends each tool request once.
  The default callbacks restore the original MCP declarations and
  unwrap the gateway's JSON. ADK keeps its MCP session handling. The
  connection uses a 5 s setup timeout and a read timeout of the
  scenario's longest wait plus dispatch time. ADK adds the system
  message `You are an agent. Your internal name is "procurement_agent".`
  Its removal has no supported switch. GPT-6.1 Sol uses LiteLLM's
  Responses bridge, with `strict: false` on FiveFold's original
  declarations. The bridge sends the fixed system message as
  `instructions` and preserves tool call ids. The local preflight
  checks the endpoint, full declarations and returned call ids.
  [OpenAI model documentation](https://developers.openai.com/api/docs/models/gpt-6.1-sol)
- **CrewAI 1.15.45.** The driver keeps three MCP attempts, native backoff,
  and a fresh session per call. It restores FiveFold's schema with
  `strict: false`, verified in the proxy record for all three
  configurations. GPT-6.1 Sol uses Responses, which its function calls
  require. The driver disables telemetry and model-client retries and
  supplies an explicit effort only when requested. CrewAI wraps the
  task in its prompt template and can force a final-answer call at its
  iteration limit.
- **CrewAI exception approved on 14 Dec 2026.** The native execution
  timeout is 30 s per attempt. An accepted status wait that needs
  longer gets its requested wait plus the scenario's dispatch time,
  rounded up to seconds. For dev-001 a full wait gets 62 s (60 s plus
  2 s). The retry count and backoff stay native. Record this choice in
  the run manifest.

## Stage 1. Free evaluation, 26 Dec 2026

The maintainer authorized only the free runs on `v0.3.0a1`
(`af1cc90c3f2500846de9f097bdfa2ca57b324ab4`). The [amendment](../../experiments/external-agents/pre-run-amendment.md)
records the initial inputs and the 27 Dec change of local inference host.
Keep results private pending review. Part 1 and every hosted Part 2
call, including calibration, remain on hold. The proposed paid limits
in this record have no spending authority.

## Development pilot, 30 Dec 2026

Validate the new C3 failure details and compare the original tool
descriptions with `recovery-v1` on the same development revision.
The [pilot plan](../../experiments/external-agents/pre-run-amendment.md#development-pilot-30-dec-2026)
deliberately selects two previously observed failure cases. Keep both
arms outside the measured cohorts. Any future evaluation using these
changes needs its own frozen inputs and approval.

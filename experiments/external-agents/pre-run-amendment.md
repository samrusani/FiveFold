# Pre-run amendment to record 0027

## Free runs authorized on 26 Dec 2026

Use the unmodified `v0.3.0a1` source for the free parts of
[record 0027](../../docs/adr/0027-external-evaluation-protocol.md).
Record all digests with the run. Provider spend is zero.

### Part 2, local models

Keep the exact accelerator and memory in the private pre-run record.
Its SHA-256 is `e5e7e5e6c8f627d117369edc27b5caf22c15bf428cf93dece8c09b921c456ffe`.
Use Ollama 0.40.25, Metal and one request at a time. Disable cloud features
and use only loopback with the two frozen Q4_K_M models below.
Set `num_ctx=32768` as in the [pilot](../../results/pilot-ollama/README.md).
Keep the other generation settings at the pinned runtime and model
defaults. Seeds refer to the harness. Record wall time separately.

| Ollama model | Manifest SHA-256 |
| --- | --- |
| `qwen3:8b` | `b3d9ba7c899cfd112df2574c6a91458a70b724c5e4e50dfffd75574b2d1648e7` |
| `granite3.3:8b` | `8f6530f220844f5defb8ca64b09803cdb3a7185240c6bc583afc0e51ff17172a` |

Keep Qwen for continuity. [IBM Granite 3.3 8B](https://huggingface.co/ibm-granite/granite-3.3-8b-instruct)
gives an independent 8B model with native tool calling and an Apache 2.0
license. Each fits the same machine. Record the model layers as well as
the manifests because repackaging can change a manifest.

Use one unscored B0, G1 and G2 no-fault check per model at C2, seed 7.
Freeze the intersection of fault, variant and contract across all three
configurations on dev-001. Run all 64 shared cells in each configuration
at seeds 7, 8 and 9 in that order. This gives 576 measured episodes per
model. Keep failures and missing cases in the planned denominators.

The tag's price file lacks Granite. Preserve the tag and its tracked
file. Record a separate hashed local rate sheet for the two model IDs
with input and output both zero. The mandatory positive study CLI cap
is a technical input for the local adapter. No API budget is granted.

### Change of inference host, 27 Dec 2026

Preserve the 166 completed Qwen episodes. For the 986 unstarted cases,
use Ollama 0.40.22 on a second local host with a different accelerator.
Send only synthetic task data over the private LAN using HTTP. Keep
credentials out of the process. The model layers match the originals.
Record each manifest separately because the packaging differs.
Flag the split Qwen triplet at F9-same_args-C3, seed 7. B0 ran on the
first host and G1 and G2 on the second. Retain the host boundary in
analysis. The original source, seeds and planned denominators stand.

### Part 3, MCP servers

Use [the three stdio fixtures](../mcp-servers/README.md) with Node
26.13.1 on the host. Pin source `c799c8552b0f27b7a33a7b9233773da144dddcf5`,
Memory 2.2.1 and Filesystem 2.4.0. Keep the lock, build image digests
and host entry-point hashes. Use fresh synthetic state per fixture and
seed. Score lost replies and duplicate delivery. Timeout before commit
is unavailable. Record preflights separately. The 14-day maintainer
review window precedes publication of any server results.

## Development pilot, 30 Dec 2026

Freeze a separate, untagged `0.3.0a2` development revision before
inference. Use the second local host with Ollama 0.40.26, the same
model layers, `num_ctx=32768` and the same zero rates. Record the
revision, harness settings, runtime, model digests and evidence hashes.
Use dev-001 with both original and enhanced tool descriptions. Run
Qwen with original descriptions first and Granite in reverse order.
The revised gateway supplies C3 stale details in both arms.

For each model and arm, run B0, G1 and G2 once without faults at C2,
seed 7. Then run G2 with F1-b-C1 and F7-late_price_up-C3 at seeds
7, 8 and 9. Keep all 36 planned cases including failures. Inspect
reads, proposals, fault firing, status or recovery, effects and reports.
This is a targeted development check. Exclude it from Stage 1 and
any estimate of general performance. No paid calls are authorized.

## Paid proposal, pending separate approval

The paid budget from the 29 Nov 2026 draft remains open. Any paid calls
require a separate dated acceptance in record 0027. No paid calibration
or measured study is authorized here.

### Adoption

PyPI Stats last-month counts, read 29 Nov 2026. Downloads count package
fetches. The SDK selection still uses the GitHub star counts in record 0027.

| SDK | Downloads over the last 30 days | Source |
| --- | ---: | --- |
| OpenAI Agents SDK | 19,938,191 | [openai-agents](https://pypistats.org/packages/openai-agents) |
| Google ADK | 11,340,636 | [google-adk](https://pypistats.org/packages/google-adk) |
| CrewAI | 2,510,785 | [crewai](https://pypistats.org/packages/crewai) |

### Prices and approval

Use [the dated price file](../../prices/api-2026-11-29.yaml) for Standard,
short-context pricing in USD. Gemini 4 Carbon uses the rates announced for
1 Dec 2026. Recheck the file against the rates that will apply on the study
date. Estimate each paid model's cost from its calibration before its
measured runs. The proxy currently holds and charges against flat input
rates. Reconcile the recorded token usage with provider costs before
publishing a cache-adjusted cost.

Propose `medium` effort for GPT-6.1 Sol across all three SDKs. Verify the
outgoing effort on every call, including retries, before comparison.
The proposed Part 1 ceiling is USD 100, with USD 30 per SDK and USD 0.50
per episode. Its unused USD 10 requires another amendment to spend.
Part 2 proposes USD 400, the six model caps in record 0027 and USD 1
per episode. Keep the proposed combined ceiling at USD 500.

Count the three C2 seed-7 calibration episodes per SDK or paid model
against all applicable limits and exclude them from analysis. Reforecast
before measured runs. Preserve spend across restarts. Stop on unknown
spend or a request whose maximum charge cannot fit the remaining limits.
Any change to the tagged execution code for a paid run requires a dated
protocol decision and a pinned revision before that run.

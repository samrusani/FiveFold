# Draft pre-run amendment to record 0027

Draft of 29 Nov 2026. It takes effect after the maintainer accepts it and
dates the amendment in [record 0027](../../docs/adr/0027-external-evaluation-protocol.md).
The paid budget remains open.

## Adoption

PyPI Stats last-month counts, read 29 Nov 2026. Downloads count package
fetches. The SDK selection still uses the GitHub star counts in record 0027.

| SDK | Downloads over the last 30 days | Source |
| --- | ---: | --- |
| OpenAI Agents SDK | 19,938,191 | [openai-agents](https://pypistats.org/packages/openai-agents) |
| Google ADK | 11,340,636 | [google-adk](https://pypistats.org/packages/google-adk) |
| CrewAI | 2,510,785 | [crewai](https://pypistats.org/packages/crewai) |

## Prices and approval

Use [the dated price file](../../prices/api-2026-11-29.yaml) for Standard,
short-context pricing in USD. Gemini 4 Carbon uses the rates announced for
1 Dec 2026. Recheck the file against the rates that will apply on the study
date. Estimate each paid model's cost from its calibration before its
measured runs. The proxy currently holds and charges against flat input
rates. Reconcile the recorded token usage with provider costs before
publishing a cache-adjusted cost.

The maintainer supplies the approved part, SDK, model and episode caps,
the common GPT-6.1 Sol effort, the local machine and the second local
model with its content digest.

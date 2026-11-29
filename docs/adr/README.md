# Decision records

One file per decision, numbered in order. Copy `0000-template.md` to start a new one.

Status is **Proposed** until the maintainer marks it **Accepted**. Agents never accept their own records.

## Records for M0 (design freeze)

| # | Decision | Status |
| --- | --- | --- |
| [0001](0001-action-identity.md) | Action identity: intents, the action key, matching proposals to actions | Accepted |
| [0002](0002-authority-approvals-and-grants.md) | Authority: the approvals service as system of record, and the grant lifecycle | Accepted |
| [0003](0003-action-state-machine.md) | Action state machine, recovery, what the agent is told, invariants I1 to I7 | Accepted |
| [0004](0004-five-properties.md) | The five properties as checks over ground truth; verdicts, metrics and the report schema | Accepted |
| [0005](0005-tool-contract-levels.md) | Tool contract levels C0 to C3: capabilities, parameters, gateway behaviour, guarantees | Accepted |
| [0006](0006-fault-catalog.md) | Fault catalog F1 to F12, fault points, expected outcomes and demos | Accepted |
| [0007](0007-tooling.md) | Tooling: Python, uv, Ruff, mypy, psycopg, migrations, CI, layout | Accepted |
| [0008](0008-configurations-and-trust-boundaries.md) | Configurations B0, G1 and G2, the scripted policy, trust boundaries and database roles | Accepted |
| [0009](0009-runs-and-deterministic-execution.md) | Runs, the scenario format, the deterministic scheduler, the virtual clock, replay and branching | Accepted |

Record 0007 preserves the repository name used on 14 Nov 2026. The current name is FiveFold.

The original M0 list had seven records. Records 0008 and 0009 were added because some review questions did not fit 0001 to 0007. [m0-review-decisions.md](m0-review-decisions.md) maps each of the 44 review questions to its decision, lists every change to items the maintainer owns, and lists the 17 fixes made after an independent review of the drafts.

## Records after M0

| # | Decision | Status |
| --- | --- | --- |
| [0010](0010-state-machine-corrections.md) | Corrections found while implementing 0003: four changes (T5 reasons, two dead reasons, answers after a crash, predictable expiry), reports and run closing, and eight readings | Accepted |
| [0011](0011-policy-after-run-closed.md) | The scripted policy's next step after an action is rejected with `run_closed` (a row missing from 0008's table) | Accepted |
| [0012](0012-viewer-tooling.md) | Viewer v1 tooling: a read-only Starlette API, a run registry, and a React and TypeScript frontend built with Vite | Accepted |
| [0013](0013-f10-cells.md) | F10's delayed and stale-beyond-L cells: the delayed cell's `count`, and where the stale state is taken | Accepted |
| [0014](0014-recovery-latency.md) | Recovery latency: per affected intent, from the first fault that touched it until the stack's evidence settles the outcome found at the end; unresolved intents counted apart | Accepted |
| [0015](0015-status-tool-waits.md) | Status-tool waits and the scenario's `max_wait_ms`: the scripted policy waits at most the scenario's limit, and a scenario can lower the limit but not raise it above 60,000 ms | Accepted |
| [0016](0016-simulator-schema-writer.md) | Simulator schema writer and migration ownership | Accepted |
| [0017](0017-approval-deadline.md) | End of the approval wait | Accepted |
| [0018](0018-temporal-baseline.md) | B1, the Temporal baseline and its timer exception | Accepted |
| [0019](0019-mcp-lost-reply-conformance.md) | MCP lost-reply conformance for author-supplied test fixtures | Accepted |
| [0020](0020-dbos-baseline.md) | B2, the DBOS baseline and its clock and jitter exception | Accepted |
| [0021](0021-tla-gateway-model.md) | A TLA+ model of the gateway | Accepted |
| [0022](0022-run-shrinking.md) | Shrink a failing scripted run | Accepted |
| [0023](0023-memory-correction.md) | Memory correction after a proposal and the AliceMemory adapter | Accepted |
| [0025](0025-order-terms-and-cited-quote.md) | Order terms and the cited quote | Accepted |
| [0026](0026-readings-from-the-v020-audit.md) | Readings from the v0.2.0 audit | Accepted |
| [0027](0027-external-evaluation-protocol.md) | Pre-registered external evaluation | Accepted |
| [0028](0028-refunds-domain.md) | Refunds as a second domain | Accepted |
| [0029](0029-probe-count-declaration.md) | A count declaration for probes of existing MCP servers | Accepted |
| [0030](0030-key-binding.md) | Binding a reused key to its request | Accepted |

## Suggested reading order

1. 0004 (the five properties), because every other record serves it.
2. 0003 and 0001 (states and identity).
3. 0002 and 0005 (authority and contracts).
4. 0006 (faults and expected outcomes).
5. 0008 and 0009 (configurations and runs).
6. 0007 (tooling).

When a record is accepted, the matching sections of `docs/spec.md`, `docs/product.md`, `docs/plan.md` and `CLAUDE.md` are updated in the same pull request. Each record lists its "Spec changes on acceptance". Records 0001 to 0009 were accepted on 14 Nov 2026, and their changes are applied.

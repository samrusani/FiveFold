# 0030: Binding a reused key to its request

Status: Accepted on 28 Nov 2026 by the maintainer
Date: 2026-11-28
Spec sections affected on acceptance: Tool contracts, Authority, Simulator, Evaluator, Gateway, Testing
Other documents affected: `docs/adr/0002-authority-approvals-and-grants.md` (rule 4), `docs/adr/0005-tool-contract-levels.md`, `CHANGELOG.md`

## Context

[0026](0026-readings-from-the-v020-audit.md), item 3, accepts this direction: "In a later contract revision, both kinds of key are bound to their original request: the caller, operation, intent and canonical business arguments, and for approval requests the normalized scope. Mismatch cases are added for both kinds." It leaves open the answer shape, the reason names and how the revision is made. This record proposes them. It changes nothing until the maintainer accepts it.

Today both kinds of key are looked up by the key alone (base commit `4af648d`):

- A write key (C2, C3): `Simulator._receive` finds a stored effect or a write in flight with `Ledger.effect_by_key` and `key_in_flight`. The SQL checks in `sim.keep_write`, the in-flight unique index and `sim.effect.idempotency_key UNIQUE` also use the key alone. A test run at C2 and C3 shows that a reused key with other arguments, another caller, another intent or another operation returns a `committed` replay of the first request, with its arguments. A key in flight answers `in_progress`.
- An approval key (rule 4 of 0002): `request_approval` returns the original approval with `repeated=True`, whatever the new scope is. This applies at every contract level.

What the existing cells do:

- No expected cell and no scripted run sends a reused key with other arguments. Across the 235 B0, G1 and G2 cells, 18 write requests reused a key and all repeated the same request. No approval key was reused. The B2 and F8 tests (150) show the same: 20 reused keys, all identical requests. B1 shares B2's key rule; its cells could not run in the investigation (no Temporal CLI), so the claim for B1 rests on the code.
- B0 scripted sends no keys. G2's keys are action ids with fixed arguments. B1 and B2 derive a key from run, worker and activity.

What the saved live results do (static scan of 1,554 cassettes under `results/`):

- Two hits of one key with other arguments, both in `pilot-ollama`. Both calls fail schema validation before the simulator, so neither reached a mismatch.
- 15 B0 `F9` cassettes (14 `gpt-6.1-sol`, 1 `claude-sonnet-5-5`) where agent-1 and agent-2 share a write key or an approval key, with the same arguments. The callers differ, because baseline credentials are the worker names. Binding the caller turns those replays into conflicts.
- 6 `gpt-6.1-sol` cassettes (`F6` early and late, C3, B0, seeds 7 to 9) reuse a write key with the same caller and arguments but a new approval id.
- None of these cassettes replays on the base commit. All 17 tried fail at model call 1 with a request hash mismatch. B0 cassettes fail in general; the two G2 cassettes tried replay. The cassettes were recorded at commit `ef2f404`.

A conflict answer also touches two readers of write answers:

- The gateway maps any rejection other than `precondition_failed` to `DESTINATION_REJECTED`, which settles an action as Failed (`gateway/sim_client.py`).
- The evaluator reads any rejected write answer at C2 and C3 as a same-key settlement (`evaluator/evidence.py`). Both would treat a conflict as proof that the earlier write never committed. It proves nothing about it.

## Choices

### 1. Names and answer shapes

Options for writes:

- W1. A new `WriteRejectReason.IDEMPOTENCY_KEY_CONFLICT`, inside `WriteRejected` (answer `rejected`). Smallest change.
- W2. A new answer class beside committed, rejected and in progress. It adds a fifth class to record 0003 and touches every answer union.
- W3. A `Refusal`. This contradicts record 0003, where writes are rejected, never refused.

Options for approvals:

- A1. A new `RefusalReason`, returned in the existing `Refusal`. `request_approval` already returns `ApprovalAnswer | Refusal`.
- A2. A new `ApprovalAnswer` status or flag. This touches the grant lifecycle's status field.

Recommendation: W1 and A1.

- Write wire string: `idempotency_key_conflict`, as 0026 suggests. The answer is `{"answer": "rejected", "reason": "idempotency_key_conflict", "detail": "..."}`.
- Approval wire string: `request_key_conflict`, enum member `RefusalReason.REQUEST_KEY_CONFLICT`. The approval key is called the client request key, so the name follows it. The answer is `{"answer": "refused", "reason": "request_key_conflict", "detail": "..."}`.
- The `detail` names the fields that differ (`caller`, `operation`, `intent_id`, `args`, or for approvals `scope`). It never carries the earlier result.
- A write conflict is recorded: a `rejected` row in `sim.write` with a `write_rejected` event, as every received write has a row. An approval refusal records nothing, as other refusals do. So no new event kind and no migration for it.

### 2. Bound fields

Writes, bound: caller, operation, intent id and the business arguments from `business_args()`, compared as stored JSON. Strict: the text `"100"` differs from the integer 100.

Approvals, bound: requester, intent id, operation and the scope as stored. The scope model already normalizes (strict integers, patterns).

Unbound, as 0026 says a transport reference may change:

- `approval_id`. A retry may cite a new approval after a revocation. Six saved F6 cassettes do this with the same key.
- `basis`. A retry may cite newer reads.
- `client_ref`. It is the attempt id and changes on every send.

Is the caller bound? Options:

- C-a. Bound, as 0026 says. A key then belongs to one caller. A worker cannot take over another worker's key, and a replay cannot leak one caller's result to another. In the 15 B0 `F9` cassettes the second worker would get a conflict instead of a replay or the original approval.
- C-b. Not bound. The 15 cassettes stay as recorded. A key is a run-wide handle, as the spec says keys are unique within a run.

Recommendation: C-a, because 0026 lists the caller and the record's purpose is that a key means one request. The cost is real: it changes what the live B0 `F9` agents would see if the study ran again. The saved results do not change (choice 7). The maintainer should confirm this one.

### 3. Binding lifetime

Options for writes:

- Narrow. A key is bound while an effect stores it or a write holding it is in flight. A write that was rejected (`precondition_failed`) or aborted leaves the key free, as today.
- Wide. The first honoured write binds the key whatever its outcome.

Recommendation: narrow. A rejected or aborted write returns or stores nothing for a later request to reuse. A client that corrects a rejected request, for example after a stale input at C3, may use its key again. A conflict rejection itself binds nothing.

An approval key is bound for ever, since the approval row is unique and never deleted.

Order of checks for a write: after the key is found, before the replay or `in_progress` answer, and before C3's conditional checks, which run at commit.

### 4. The gateway

A conflict cannot come from the gateway today. Its key is the action id, and an action's caller, operation, intent and arguments are fixed.

Options:

- G-a. Leave the mapping. A conflict becomes `DESTINATION_REJECTED` and the action Failed. This is unsafe: the earlier write may have committed.
- G-b. Classify a write conflict as an unknown answer. The action stays OutcomeUnknown and follows its contract level's recovery: retry, probe or escalation. It never settles negative.

Recommendation: G-b. Add an invariant test that a gateway request never conflicts. A `request_key_conflict` refusal at the approval check already raises `Unreachable` and retries. Which `Reason` names it, and whether this needs a new one, is for the maintainer. States and transitions do not change.

### 5. The evaluator

A conflict is a definitive rejection of the mismatching request itself, so that request counts as `REJECTED`. It is not `SAME_KEY_REJECTED` for any other request with the key. The earlier request stays unsettled unless other evidence settles it.

This builds after record 0026 item 2. Item 2 edits the same `_gather` and `_finding` code to exclude `FORBIDDEN` and to read recorded capabilities. Build both under one rule: only a rejection that follows an authoritative key lookup of the same request settles it. If the item 2 pull request is not yet merged, stack on it.

### 6. "A later contract revision"

C2 and C3 are capability presets. Binding is part of what it means to honour a key, so it is not a separate capability. Approval key reuse is outside the levels.

Options:

- R1. Apply in place at C2 and C3. Amend record 0005, the spec's Tool contracts and the changelog with dated notes ("Amended on <date> by record 0030"). No new level, capability or marker. No cell changes.
- R2. R1 plus a revision number in `sim.run` (for example `contract_revision`), shown in the run record and the viewer. It needs a migration and changes to `SimConfig`, setup and the evaluator's records. It records which rule a run used. It does not keep the old behaviour for replays.
- R3. A new capability, such as `key_binding`, or new levels.
  - As a capability in the presets, every C2 and C3 cell runs under it, which is R1 with more machinery. It changes the `sim.run.capabilities` check, `Capability`, gateway recovery (defined only for four presets), the evaluator and the docs.
  - Outside the presets, the default destination stays unbound and the mismatch cases need a custom combination.
  - New levels double the C2 and C3 cells (235, 72, 72 and 80 today). Levels are the maintainer's.

Recommendation: R1. R2 is an optional addition if the maintainer wants runs to name the rule. Not R3: it adds cost and cells and changes nothing a run can observe.

### 7. Saved results

Saved results under `results/` stay history. Nothing there is edited. The change is stated in the changelog with a date.

The exposure, from the static scan:

- 15 B0 `F9` cassettes would see a conflict if the caller is bound and they replayed on the new code.
- 6 B0 `F6` C3 cassettes stay replays, because the approval id is unbound.
- 2 `pilot-ollama` hits never reach the simulator.
- None of these cassettes replays on the base commit, so the new code cannot make a saved playback worse. Their `playback.json` records matched at the study commit `ef2f404`. To check them against the new simulator, play them at that commit's code with the simulator change, which needs their original databases.

G2 saved playback is unaffected by construction: a gateway never reuses a key with another request. A sample of two G2 cassettes replays on the base commit.

### 8. The build plan

Each is one pull request, small, with a test that fails on the base commit.

1. This record, accepted. No code.
2. Simulator writes.
   - New `WriteRejectReason`; a ledger helper that returns the first honoured write for a key with caller, operation, intent and arguments; `insert_write` takes a rejection.
   - `Simulator._receive` compares after a key is found and records a conflict as a rejected write.
   - Migration `0019` replaces `sim.keep_write` (with `SET search_path = pg_catalog, pg_temp`, as in 0018): a `replayed` write needs an effect whose write has the same binding, an `in_progress` write needs an in-flight write with the same binding, and a conflict needs a held key with another binding.
   - Tests: per field (caller, operation, intent, arguments) at C2 and C3, for a committed key and a key in flight (split path); a plain retry still replays; a changed `client_ref`, `basis` or `approval_id` still replays; a rejected or aborted first write frees the key; a schema test for the trigger. Update the Hypothesis machine to track key to binding, and `check_ground_truth` to assert binding on every replay and `in_progress` row.
3. Simulator approvals. New `RefusalReason`; `request_approval` compares and refuses. Replace `test_a_repeated_client_request_key_returns_the_original` with a plain repeat and a conflict per field. Update the machine's approval rule.
4. Evaluator, after record 0026 item 2: the exclusion in choice 5, with unit tests in which request B conflicts with an unknown request A and A stays unsettled.
5. Gateway: the mapping in choice 4, a unit test, and the invariant test.
6. Docs and cell replay: the amendments with dated notes, the changelog, and a replay of `tests/pg/test_expected.py` (235 cells), `test_b1.py` and `test_b2.py` (72 each, B1 needs the Temporal CLI), and `test_f8.py` (80). The mismatch cases are deterministic tests, not new expected cells, because a mismatch is not a fault. Cell-level cases would need a new fault ID and variant in record 0006.

Pull requests 2 and 3 are independent. Pull request 4 follows item 2's.

## Decision

Accepted by the maintainer on 28 Nov 2026, with the recommendation for each choice in this record:

1. Writes get `WriteRejectReason.IDEMPOTENCY_KEY_CONFLICT` (`idempotency_key_conflict`) inside `WriteRejected`. Approval requests get `RefusalReason.REQUEST_KEY_CONFLICT` (`request_key_conflict`) inside `Refusal`.
2. A write key is bound to its caller, operation, intent and business arguments. An approval key is bound to its requester, intent, operation and scope. The approval id, basis and client reference stay unbound. The caller is bound.
3. A write key is bound only while an effect stores it or a write holding it is in flight; a rejected or aborted write frees it. An approval key stays bound.
4. The gateway counts a conflict as unknown, never Failed, with the existing reason `SERVER_ERROR`, and an invariant test shows that the gateway never sends a conflicting request.
5. A conflict is never same-key settlement evidence. The evaluator change builds after record 0026 item 2, under one rule.
6. The binding applies in place at C2 and C3, with dated notes in record 0005, the spec's Tool contracts and the changelog. No new contract level or capability. Saved results stay as published.
7. Mismatch cases are deterministic tests, not a fault with an ID.

## Consequences

- A reused key with another request stops returning another request's result. A retry of the same request is unchanged.
- No expected cell changes, and no scripted run changes. The cells to replay are listed in choice 8.
- A live agent that shares a key across workers, or reuses one for another request, now gets a conflict. The 15 saved B0 `F9` runs show that this happens in practice.
- The simulator's SQL checks the binding too, so a replay row with another binding cannot be written.
- Spec changes on acceptance: Tool contracts (the `idempotency_key` row), Authority (rule 4 of 0002), Simulator, Evaluator, Gateway and Testing, plus a dated note on record 0005 and the changelog.

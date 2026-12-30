# Study episode diagnostics

The study command writes a JSON file for each started episode under
`OUT/diagnostics/CELL-seed-SEED.json`. Use the same episode name to find the
evaluation in `OUT/` or `OUT/spend-cap/` and the live cassette in `OUT/cassettes/`.
The evaluator's report reads the result files in `OUT/`. Keep its verdicts and
denominators when using diagnostics to investigate a run.

The diagnostic format is `fivefold-study-diagnostics/1`.

| Field | What it measures |
| --- | --- |
| `model_responses` | Logged answers and synthetic spend-cap refusals counted separately, including on an abort before the cassette was finalized. A refusal is saved for playback without contacting a model. A timeout without an answer contributes to neither count. |
| `agent_tools` | Fact answers delivered to workers, by tool. A missing fact and an invalid-arguments reply have separate counts. Write proposals and report calls count original messages sent by workers. |
| `gateway_proposals` | Gateway records of newly admitted actions, calls attached to an existing action and refusals by reason. This field is null for direct baselines. |
| `faults_planned`, `faults_fired` | The resolved plan entries and the harness's firing records. A fault that fires before its application fails still has a firing record. `fault_shaped_answers` counts the extra F10 records for answers it shaped. |
| `destination` | Original writes sent and delivered, transport copies delivered, rejections returned to the caller and effects committed in the simulator ledger. A write can be sent without reaching the destination or commit without returning an answer. |
| `reports` | Valid and invalid report rows in the harness, invalid-arguments and inconsistent-report answers delivered to workers, whether a report counted, and the evaluator's property 5 verdict. A reported success can be untrue even when the report has the right shape. |
| `workers`, `execution_error` | Worker end counts, including observed model timeouts, and a category for an episode that aborted. Simulator and simulator fault application exceptions have separate categories. An aborted episode can contain partial counts. |
| `cassette` | Whether recording was enabled and how many replies it saved. Live recordings expose model output counts for parser-invalid tool calls, named write and report calls, and arguments in B0 calls that fail request-model validation. |

Model output counts come from the parsed replies in the cassette. B0 schema
errors are checked against the request models because those locally rejected
calls can leave no transport message. Wire counts measure what reached the
harness. A single call can appear in both sources. A read served by the
simulator can miss the worker if the reply is lost. For the same reason a
gateway proposal record can exist without a reply arriving.

When a provider times out, its unanswered call cannot be recorded. An empty
cassette has `state: "empty"`. An empty or partial cassette with an identified
model timeout has `replay: "unplayable_model_timeout"`. Other recordings have
`replay: "unverified"` until explicitly replayed. A scored timeout keeps its
original evaluation. A run that aborts keeps its execution error, and any
available diagnostic counts cover only the work it had recorded by then.

The artifact contains counts, fixed categories and fault identifiers. It omits
tool arguments, raw outputs, report claims and error messages. If diagnostic
collection fails, the file has `collection: "unavailable"` and the episode keeps
its regular outcome.

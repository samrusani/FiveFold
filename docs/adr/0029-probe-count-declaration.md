# 0029: A count declaration for probes of existing MCP servers

Status: Accepted on 28 Nov 2026 by the maintainer
Date: 2026-11-28
Spec sections affected on acceptance: MCP lost-reply conformance test (Later releases and Testing), and `docs/conformance.md`. Amends record 0019 and Part 3 of record 0027.

## Context

Record 0027, Part 3, runs the lost-reply conformance probe against the public MCP Memory and Filesystem servers. It uses three cases: Memory `create_entities`, Filesystem `create_directory` and Filesystem `append_file`. The build team could not write the fixtures, because record 0019's fixture format cannot express them.

1. **The probe must return `{count, matches}`.** `Probe` in `src/fivefold/conformance/fixture.py` requires an integer `count` and a Boolean `matches`, and rejects any other field. The reference servers return other shapes. Checked in the npm releases `@modelcontextprotocol/server-memory` 2.2.2 (`dist/index.js`) and `@modelcontextprotocol/server-filesystem` 2.4.1 (`dist/server.js`):
   - Memory `open_nodes` returns `structuredContent: {entities, relations}`. Unknown names are skipped, so a missing entity gives an empty list, not an error.
   - Every Filesystem tool returns `structuredContent: {content: <string>}`. `list_directory` returns one line per entry, `[DIR] name` or `[FILE] name`. `read_multiple_files` returns `path:\ncontent\n` per file, joined by `\n---\n`, and reports a missing file as text (`path: Error - ...`) instead of failing. `read_text_file` and `get_file_info` fail on a missing path, and the runner treats a failed probe as a test error before the first write.
2. **The stdio transport has no environment.** `Stdio` allows only `command` and `args`. Memory reads its file path from `MEMORY_FILE_PATH`.
3. **Token rendering replaces whole strings only.** `render` in `fixture.py` replaces a value only when the entire string equals a token. A path argument can be `{{namespace}}` but not `root/{{namespace}}`. The Filesystem server resolves a relative path against its allowed directory (`resolveRelativePathAgainstAllowedDirectories` in `dist/lib.js`), so a path argument of exactly `{{namespace}}` names a file or directory in the fixture's allowed directory.

The maintainer chose to amend the format (option A of the report on the preflight) over a proxy shim. This record proposes the smallest amendment that expresses the three cases. Fixtures that omit the new field behave exactly as now. Record 0019's cases, verdict rules, exit codes and report fields are unchanged.

## Choices

### 1. How a probe reports a count

- **A. An optional `count` declaration in the probe section (recommended).** The runner derives `count` from the probe's reply by a rule from a closed set. No code and no expressions.
- B. A proxy shim that wraps the server and adds a counting tool. Rejected by the maintainer: FiveFold-written code would sit between the runner and the pinned build, and the published verdict would describe the shim as well as the server.
- C. Leave the format as is and drop Part 3. Rejected by the maintainer.

### 2. The rules

The declaration reads `{"rule": ..., "field": ..., "text": ...}`. `field` names one top-level key of the reply's `structuredContent`. A path into nested objects is not needed by these servers and is not proposed.

- `length`: the value at `field` must be a list. `count` is its length.
- `lines_equal`: the value at `field` must be a string and `text` is required. The runner splits the string on `\n` and counts the lines equal to `text`. It trims nothing. Whole-line equality avoids prefix collisions, such as `ns1` matching inside `ns10`.
- `occurrences` (count of a substring in a string) is **not proposed**. None of the three cases needs it, because `append_file` writes a whole line and `lines_equal` counts it. A later record can add it.

Recommendation: `length` and `lines_equal` only. Memory needs `length`. Both Filesystem cases need `lines_equal`.

A missing `structuredContent`, a missing `field`, a value of the wrong type or a probe error is a test error, as for a probe today.

`text` is the one place where tokens are replaced inside a string, not only as a whole value. `{{namespace}}` and `{{expected_effect}}` are replaced as substrings. `{{expected_effect}}` requires a string expected effect. This is what lets `text` be `[DIR] {{namespace}}`. Argument rendering is unchanged.

### 3. `matches` and `settled`

- **Recommended:** for a derived count, `matches` is true when `count` is at least 1. The runner then passes a case only if the settled count is exactly 1, which is the same test as now. A derived probe does not check the effect's contents. For Memory it checks that an entity of that exact name exists; for `create_directory`, that a directory entry of that name exists; for `append_file`, that the appended line appears the counted number of times. The published verdict states this definition, as record 0027 already requires.
- `settled` stays absent, as for a probe that omits it. A fixture that declares `count` must set `terminal_replies_settle` to true, and the fixture validator rejects false. All three servers finish their write before they reply: Memory awaits its save inside the lock (`createEntities`), and Filesystem awaits the file operation. The build team checks this again at the pinned commit.
- Alternative: derive `matches` from a second declared rule. Rejected as more surface than these cases need.

### 4. Fixture validation with a count declaration

Today every tool must receive the namespace token and the probe must receive the expected-effect token in their arguments. The Filesystem `list_directory` probe takes only a path, and `open_nodes` takes only names. Recommended: when `count` is declared, the probe satisfies the namespace rule if the token appears in its arguments or in `text`, and the expected-effect rule no longer applies, because `matches` does not compare contents. Writes keep both rules as they are. Without `count`, validation is unchanged.

### 5. Server environment

- **Recommended: use `env` as the stdio command, with no new field.** For example `"command": "env"` and `"args": ["MEMORY_FILE_PATH=/abs/path/memory.jsonl", "node", "server.js"]`. It needs no format change. The path is in the fixture file, so the declared state is visible. Limit: Unix-like systems. The build team confirms that `env` is found on the runner's inherited `PATH`.
- Alternative: an optional `env` map on `Stdio`. Cleaner for Windows, but it changes the stdio schema and adds a way to pass values the report must then keep out of its output. Not needed here.

### 6. Namespace isolation

- **Memory:** the entity name is exactly `{{namespace}}`. Each case has its own namespace, so entities never collide. The fixture points `MEMORY_FILE_PATH` at a file in a fresh temporary directory made for the run, so no earlier run's state is present. The file is shared by the three cases of one run, which is safe because each uses a different name.
- **Filesystem:** the server's one allowed directory is a fresh empty temporary directory made for the run. Each case's object is `{{namespace}}` directly inside it: a directory for `create_directory`, a file for `append_file`. A fresh directory per namespace is not possible, because the allowed directory is a start argument and the namespace is known only at run time. The namespaced name inside a fresh allowed directory gives the same isolation.
- The README of the fixtures says how to create the temporary path and write it into a copy of the fixture before a run. The checked-in fixtures carry a placeholder path and the one line that holds the server command.

### 7. The three cases

All three use `retry_identity` `none`, `supported_cases` `lost_reply` and `duplicate_delivery`, and `terminal_replies_settle` true. Excerpts, with the server command elided:

Memory, `create_entities` (positive control, idempotent by name):

```json
"write": {"name": "create_entities", "arguments": {"entities": [
  {"name": "{{namespace}}", "entityType": "synthetic", "observations": ["probe"]}]}},
"probe": {
  "name": "open_nodes", "arguments": {"names": ["{{namespace}}"]},
  "count": {"rule": "length", "field": "entities"}}
```

Filesystem, `create_directory` (positive control, idempotent by path):

```json
"write": {"name": "create_directory", "arguments": {"path": "{{namespace}}"}},
"probe": {
  "name": "list_directory", "arguments": {"path": "."},
  "count": {"rule": "lines_equal", "field": "content", "text": "[DIR] {{namespace}}"}}
```

Filesystem, `append_file` (informative; each call appends again):

```json
"write": {"name": "append_file", "arguments": {"path": "{{namespace}}", "content": "synthetic append\n"}},
"expected_effect": "synthetic append",
"probe": {
  "name": "read_multiple_files", "arguments": {"paths": ["{{namespace}}"]},
  "count": {"rule": "lines_equal", "field": "content", "text": "{{expected_effect}}"}}
```

`read_multiple_files` is the probe for `append_file`, because it returns a missing file as text, so the count before the first write is 0 and not a probe error. The header line `path:` is not equal to the counted text. Expected outcome: Memory and `create_directory` pass with one effect. `append_file` fails with a count of 2 and the reason `a retry places a second effect` in the lost-reply case. That is the tool's documented behaviour, not a server fault, and the published description says so.

The `list_directory` argument `"."` and the `read_multiple_files` behaviour are read from the source and not yet run. The build team runs each probe against the npm releases and then the pinned build before measuring.

### 8. Report

The report adds, per case, the rule name of the count declaration (or `reported` when the probe returned `count` itself). It still excludes raw arguments, keys, `text` and reply bodies.

## Decision

Accepted by the maintainer on 28 Nov 2026, with the recommendation for each of the five points:

1. The optional count declaration, with the rules `length` and `lines_equal`.
2. `matches` is true when the count is at least 1, with the narrower validation of choice 4.
3. Server environment goes through `env` as the stdio command; there is no new field.
4. Isolation by namespaced names inside a fresh state file or directory per run.
5. The published definition of the durable effect for these servers names what the derived probe checks: that the effect exists and how many times, not its contents.

## Alternatives considered

See Choices. Also considered: counting with `occurrences` on `append_file`, rejected for a larger rule set than the cases need; and putting the count rule in the server command line, rejected because it hides measurement in code.

## Consequences

- Existing fixtures, the two repository fixture servers and every existing test keep their behaviour. A fixture that declares `count` is a new valid input.
- The runner gains a small, closed rule evaluator. The fixture model gains one optional object. No dependency is added.
- Tests on acceptance: unit tests for each rule (a count of 0, 1 and 2; a missing field; a wrong type; a prefix collision for `lines_equal`); a validator test for `terminal_replies_settle` false with `count`; a runner test with a derived-probe mode in `tests/fixtures/mcp_conformance_server.py` that returns `{content: string}`, passing for the deduplicating server and failing with a count of 2 for the repeating one.
- Spec changes on acceptance: describe the optional count declaration in `docs/spec.md` (MCP lost-reply conformance test) and `docs/conformance.md`; add a dated note to record 0019, "Amended on <date> by record 0029"; add a dated note to Part 3 of record 0027 saying the fixtures use the count declaration and the `env` command. Record 0027 is not in this branch's base, so its note goes in with the pull request that carries it.
- The measured runs still use builds of the pinned commit `c799c855`. The npm releases serve only as a preflight.

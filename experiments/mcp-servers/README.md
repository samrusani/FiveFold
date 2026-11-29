# MCP server fixtures

Three fixtures for the lost-reply conformance command, as record 0027 Part 3 plans. They use the `count` declaration of record 0029, because the servers return no `count`. See [the conformance guide](../../docs/conformance.md).

The measured runs use builds of the pinned source commit `c799c8552b0f27b7a33a7b9233773da144dddcf5`, not the npm releases. The npm releases `@modelcontextprotocol/server-memory@2.2.2` and `@modelcontextprotocol/server-filesystem@2.4.1` served only for a preflight whose results are not published.

## The fixtures

Each fixture runs the server over stdio and checks `lost_reply` and `duplicate_delivery`. `timeout_before_commit` is not supported, because the servers have no hooks. Each uses retry identity `none` and `terminal_replies_settle` true: both servers finish their work before they reply. Every case gets a fresh namespace; the namespace is the entity name or the path.

| File | Write | Probe and count | Expected result |
| --- | --- | --- | --- |
| `memory-create-entities.json` | Memory `create_entities`, one entity named by the namespace. | `open_nodes` on that name; `length` of `entities`. | Pass in both cases. A positive control: an existing name is skipped. |
| `filesystem-create-directory.json` | Filesystem `create_directory` on the namespace. | `list_directory` on `.`; `lines_equal` of `[DIR] {{namespace}}`. | Pass in both cases. A positive control: an existing directory succeeds silently. |
| `filesystem-append-file.json` | Filesystem `append_file` of `synthetic append\n` to the namespace file. | `read_multiple_files` on that file; `lines_equal` of `{{expected_effect}}`. | Fail in both cases with a count of 2. The informative case: each call appends again. |

`read_multiple_files` serves as the `append_file` probe because it reports a missing file as text. The count before the first write is then 0, not a probe error.

The derived probe checks that the effect exists and how many times. It does not check contents. Publish this definition with each verdict. A fail on `append_file` is the documented behaviour of an append, not a server fault: the verdict says what a retry does to this tool's effect.

## State and isolation

- **Memory:** `MEMORY_FILE_PATH` comes from the `env` program, which is the stdio command. Use a fresh temporary directory for each run. The file is shared by the cases of one run, which is safe because each case uses a different entity name.
- **Filesystem:** the one allowed directory is `@STATE_DIR@/allowed`, a fresh empty directory for each run. Each case's object is named by its namespace directly inside it, because a relative path resolves against the allowed directory.

## Placeholders and the server command

The checked-in files hold placeholders. Replace `@STATE_DIR@` (a fresh directory for this run), `@MEMORY_SERVER@` and `@FILESYSTEM_SERVER@` (the root of each server's build, which holds `dist/index.js`). The server command is the tail of `transport.args` in each file: the `node ... dist/index.js` pair, after `env` and its variable for Memory. Change only that to point at another build.

```sh
run=$(mktemp -d)
mkdir "$run/allowed"
for f in memory-create-entities filesystem-create-directory filesystem-append-file; do
  sed -e "s#@STATE_DIR@#$run#g" \
      -e "s#@MEMORY_SERVER@#/path/to/memory-build#" \
      -e "s#@FILESYSTEM_SERVER@#/path/to/filesystem-build#" \
      experiments/mcp-servers/$f.json > "$run/$f.json"
  for seed in 7 8 9; do
    uv run python -m fivefold.conformance --fixture "$run/$f.json" --seed $seed --json \
      > "$run/$f-seed$seed.json"
  done
done
```

Use a new `$run` for every fixture run so the Memory file and the allowed directory start empty. The cases above need `env` and `node` on the `PATH`; they are for Unix-like systems.

## Steps the build team still owes

1. Check the three tools at `c799c855`: Memory `create_entities`, Filesystem `create_directory` and Filesystem `append_file`. Confirm each exists with the same input and output as in the npm releases, that `create_entities` skips an existing name, that `create_directory` succeeds silently on an existing directory and that `append_file` appends exactly as given. Also confirm `open_nodes`, `list_directory` and `read_multiple_files` return the shapes the probes read (`entities`, and `content` as a string), and that both servers finish their work before they reply. If `append_file` is missing at the pin, move the pin by a dated amendment to record 0027.
2. Build each server from that source in an isolated local build. Keep the lock and the image digest.
3. Switch each fixture's command to the build: set `@MEMORY_SERVER@` and `@FILESYSTEM_SERVER@` to the builds' roots, or edit the `node ... dist/index.js` pair if the build starts differently.
4. Run each fixture at seeds 7, 8 and 9 and keep the raw reports. Give the maintainers the results 14 days before publication, as record 0027 requires.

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

## Build the pinned source

Use Node 26.13.1 and the source repository's lockfile. The pinned
source builds Memory 2.2.1 and Filesystem 2.4.0. The lockfile's SHA-256
at that commit is
`923d2b0e484e31e1fdeb103bb8dbec2637df3bb14fdc41a02836f1e1ecb712a7`.

```sh
servers=$(mktemp -d)
git -C "$servers" init
git -C "$servers" fetch --depth 1 https://github.com/modelcontextprotocol/servers.git \
  c799c8552b0f27b7a33a7b9233773da144dddcf5
git -C "$servers" checkout --detach FETCH_HEAD
npm --prefix "$servers" ci -w src/memory -w src/filesystem
npm --prefix "$servers" run build -w src/memory -w src/filesystem
```

The pin's Memory probe returns a structured `entities` list from
`open_nodes`. Both Filesystem probes return a structured `content`
string. The directory tool marks directories with `[DIR]`. The
multiple-file tool reports a missing file as text. The source awaits
the entity creation, directory creation and append before replying.
These checks were made on 29 Nov 2026 in Memory's
[`src/memory/index.ts`](https://github.com/modelcontextprotocol/servers/blob/c799c8552b0f27b7a33a7b9233773da144dddcf5/src/memory/index.ts)
and Filesystem's
[`src/filesystem/server.ts`](https://github.com/modelcontextprotocol/servers/blob/c799c8552b0f27b7a33a7b9233773da144dddcf5/src/filesystem/server.ts).

## Substitute build roots and run

Replace `@STATE_DIR@` with a fresh directory for each fixture and seed.
The two build roots replace `@MEMORY_SERVER@` and `@FILESYSTEM_SERVER@`.
The command for each server ends with `node …/dist/index.js`.

```sh
reports=$(mktemp -d)
for seed in 7 8 9; do
  for fixture in memory-create-entities filesystem-create-directory filesystem-append-file; do
    run="$reports/$fixture-$seed"
    mkdir -p "$run/allowed"
    sed -e "s#@STATE_DIR@#$run#g" \
        -e "s#@MEMORY_SERVER@#$servers/src/memory#g" \
        -e "s#@FILESYSTEM_SERVER@#$servers/src/filesystem#g" \
        "experiments/mcp-servers/$fixture.json" > "$run/fixture.json"
    code=0
    uv run --locked python -m fivefold.conformance --fixture "$run/fixture.json" \
      --seed "$seed" --json > "$run/report.json" || code=$?
    if [ "$code" -gt 1 ]; then
      printf 'Review %s\n' "$run/report.json" >&2
      exit "$code"
    fi
  done
done
```

These commands also serve the local preflight. Keep preflight reports
private. For measured runs, save the source commit, lockfile and build
image digests with the manifest. Record 0027 sets the maintainers'
review period before publication.

# Live integration fixtures

These markdown fixtures are used by live integration tests. Tests no longer require a pre-seeded graph: every test run provisions its own unique Logseq namespace (`lsmcp-it-<timestamp>-<rand>`) from these files via the Logseq HTTP API and deletes every page in that namespace afterwards.

## Requirements

- Logseq running with the HTTP API enabled.
- `LOGSEQ_API_TOKEN` exported in the shell.
- Any active graph works. The run namespace is checked to be absent first and the test fails if it already exists instead of reusing or overwriting it.

Optional lock: export `LOGSEQ_TEST_GRAPH_NAME="<name>"` to make tests fail when a different graph is active.

## Fixture pages

- `pages/parity-page.md` is seeded as `<run-namespace>/Phase 04 Parity Fixture` and checked for duplicate UUIDs and expected nesting.
- `pages/write-sandbox.md` is seeded as `<run-namespace>/Phase 04 Write Sandbox` as the only write target.

Journal tests create a few future-dated journal pages. They refuse to overwrite an existing journal page and delete only the pages created by the test.

## Run

```bash
export LOGSEQ_API_TOKEN="..."
uv run pytest tests/integration/test_live_graph.py tests/integration/test_mcp_stdio.py -x -q -m integration
```

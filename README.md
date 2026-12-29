# lsmcp

<p align="center"><img src="icon.svg" width="64" alt="lsmcp logo"></p>

Python MCP server for Logseq.

## Overview

`lsmcp` exposes Logseq read/write tools over MCP for clients like Claude Desktop. Python sibling of [lsmcp-node](https://github.com/linwalth/lsmcp-node): same conventions, 40 tools across core reads, navigation/graph analysis, and verified writes. Uses Logseq's local HTTP API, deduplicates blocks by UUID at read time, returns lean responses by default. See [Behavior](#behavior) and [Tools](#tools).

## Quick Start

### Requirements

- Python 3.12+: `python3 --version`
- `uv`: `uv --version`
- Logseq Desktop running with the API enabled: `Settings -> Features -> Enable developer mode -> Enable API server`
- `LOGSEQ_API_TOKEN` from `Settings -> Features -> API server -> API token`

### Install

```bash
set -euo pipefail
cd /path/to/lsmcp
uv sync
```

### Token

`lsmcp` reads the token from `LOGSEQ_API_TOKEN`. Cache it once instead of exporting every time:

```bash
uv run lsmcp --login    # prompts, writes ~/.config/lsmcp/token (0600)
uv run lsmcp --logout   # forget the cached token
```

Resolution order: `LOGSEQ_API_TOKEN` env → cached token file.

### Run and Transports

The default transport is **streamable HTTP** (endpoint `/mcp` on `127.0.0.1:8765`). stdio is available for Claude Desktop and other stdio-only MCP clients.

```bash
# streamable HTTP (default) — no flags needed
LOGSEQ_API_TOKEN=<token> uv run lsmcp

# stdio (for Claude Desktop and stdio-only clients)
LOGSEQ_API_TOKEN=<token> uv run lsmcp --transport stdio
```

First run should start without a traceback and answer `health` with `{"status":"ok",...}`.

Options (flags override env vars):

| Flag | Env | Default | Notes |
|------|-----|---------|-------|
| `--transport` | `MCP_TRANSPORT` | `http` | `http` \| `stdio` \| `sse` (`http` aliases `streamable-http`) |
| `--host` | `MCP_HOST` | `127.0.0.1` | Bind host for http/sse transports |
| `--port` | `MCP_PORT` | `8765` | Bind port for http/sse transports |

- `uv run lsmcp --help` prints usage.
- `--port` accepts 0–65535.
- HTTP binds to loopback by default; if you expose it on `0.0.0.0`, put it behind an authenticated reverse proxy (this release does not enforce its own bearer token).
- `LSMCP_PARENT_WATCH=1` on non-stdio transports exits when the parent closes stdin.

Additional environment variables:

| Env | Default | Notes |
|-----|---------|-------|
| `LOGSEQ_API_URL` | `http://127.0.0.1:12315` | Logseq API base URL |
| `LOGSEQ_CACHE_TTL_SECONDS` | `60` | Read-response cache TTL (0 disables) |
| `LOGSEQ_API_TIMEOUT` | `30` | API request timeout in seconds |

## MCP Client Config

Claude Desktop example (stdio transport):

```json
{
  "mcpServers": {
    "lsmcp": {
      "command": "uv",
      "args": [
        "run",
        "--project",
        "/path/to/lsmcp",
        "lsmcp",
        "--transport",
        "stdio"
      ],
      "cwd": "/path/to/lsmcp",
      "env": {
        "LOGSEQ_API_URL": "http://127.0.0.1:12315",
        "LOGSEQ_API_TOKEN": "<token>"
      }
    }
  }
}
```

Replace `/path/to/lsmcp` with the absolute path to your cloned repo. Cursor, VS Code MCP, and other clients use the same `command`/`args`/`cwd`/`env` shape.

## Behavior

### Argument handling

Tool arguments are coerced and validated before a handler runs:

- structured fields (`blocks`, `properties`, `ops`, `query.inputs`, `remove`) may be sent as a JSON string (some MCP clients stringify them) and are unwrapped back into arrays/objects;
- numeric/boolean scalars sent as strings (`"50"`, `"true"`) are converted;
- explicit `null` for an optional non-nullable field (e.g. `limit: null`) falls back to the default;
- arguments that do not match the tool schema are rejected instead of failing deep inside a handler.

### Errors and readbacks

- Logseq reports errors as HTTP 200 with `{"error": "..."}`; `lsmcp` detects these payloads and raises instead of silently succeeding.
- Only idempotent (read) API calls are retried on 5xx/transport errors; writes are never replayed on transport failures.
- `block_update` polls readback and resends the same idempotent update once if Logseq's eventual write is not yet visible; `rename_page` and move verification poll similarly.
- `block_update`, `page_create`, `rename_page` add a `warning` field when readback still diverges instead of failing silently.

### Journal pages and Logseq versions

- Journal tools accept ISO dates (`yyyy-MM-dd`).
- Older/file graphs title journals `yyyy-MM-dd`; newer versions store natural titles such as `Jan 28th, 2027` with a `journalDay` number.
- `lsmcp` detects the graph's format, creates via the matching API (`createJournalPage` or `createPage` with `journal: true`), resolves by title or `journalDay`, and accepts both `original-name`/`originalName` and `journal-day`/`journalDay`.

## Tools

<p align="center"><img src="./demo.svg" width="720" alt="lsmcp architecture"></p>

`page_create`, `block_append`, `block_prepend`, `block_insert`, `journal_append`: slim by default, `return_blocks=true` for full tree. `block_update`, `page_set_properties`, `block_set_properties`, `move_block`: readback/verification-aware. `block_update`, `page_create`, `rename_page`: `warning` on readback divergence (see [Behavior](#behavior)).

| Tool | Description |
|------|-------------|
| `health` | Ping Logseq; return graph name and page count |
| `get_page` | Page entity + deduplicated block tree; options `depth`, `max_chars`, `metadata=false`, `section` (heading subtree); ISO dates resolve to journal pages via `journalDay` |
| `get_block` | Get block by UUID |
| `list_pages` | List pages, optional namespace filter (limit truncates); `slim=true` drops properties; system/import pages hidden unless `include_system=true` |
| `search_pages` | Find pages by name fragment; returns full paths; `slim=true` drops properties; `include_system=true` shows system pages |
| `list_namespace` | List all pages beneath a namespace without truncation |
| `list_namespace_tree` | Namespace hierarchy tree (parents with nested children) |
| `list_children` | Immediate child pages of a page/namespace (one level only) |
| `get_references` | Backlinks to a page; slim default (50 pages, 200-char content), `full=true` for all |
| `forward_links` | Pages THIS page links to (outbound wikilinks) |
| `graph_stats` | Whole-graph snapshot: page counts, top namespaces (call first) |
| `page_outline` | Flat truncated progressive-disclosure outline (`get_page` lighter) |
| `expand_references` | Expand backlink neighborhood up to N BFS hops |
| `cross_reference` | Pages linking to BOTH pages (backlink intersection) |
| `namespace_stats` | Namespace stats: depth distribution, child namespaces |
| `search` | Unified search over page NAMES and BLOCK CONTENTS (pages + blocks) |
| `search_blocks` | Full-text search over BLOCK CONTENTS; `full=true` for untruncated content |
| `list_blueprints` | Page-structure templates under `blaupausen/` |
| `get_blueprint` | Headed-block layout of a blueprint for matching graph conventions |
| `get_conventions` | Structured writing-convention JSON; graph-aware (worldbuilding graph only, else generic note) |
| `get_namespace_map` | Namespace map (static purpose + live page counts, existing namespaces only) |
| `validate_page` | Lint page: dead links, em-dashes, CJK, bullet prefixes, title redundancy |
| `orphan_report` | Pages with zero backlinks, classified by orphan policy |
| `similar_pages` | Near-duplicate page names via fuzzy matching |
| `query` | Datalog query on Logseq's indexed DB; inline values via `%1`,`%2` placeholders |
| `page_create` | Create page with optional properties and initial blocks |
| `block_append` | Append blocks; flat strings or nested objects with content, properties, children |
| `block_prepend` | Prepend blocks to top of page (above existing content) |
| `block_insert` | Insert blocks before, after, or as child of a target block by UUID |
| `block_update` | Update block content by UUID (readback polling; resends once if stale; warning on remaining mismatch) |
| `block_delete` | Delete block by UUID |
| `page_set_properties` | Upsert page properties |
| `block_set_properties` | Upsert/remove block properties by UUID |
| `batch_edit` | Apply edits in one call: append/prepend/insert/update/delete/move |
| `delete_page` | Delete page by name |
| `rename_page` | Rename page old_name to new_name |
| `move_block` | Move block before, after, or as child of target block |
| `journal_today` | Get or create today's journal page; return block tree |
| `journal_append` | Append blocks to journal page for ISO date (creates if needed) |
| `journal_range` | Existing journal entries between start_date and end_date (inclusive) |

## Tests

Unit tests (no Logseq required):

```bash
uv run pytest -q --ignore=tests/integration
```

Live integration tests (`LOGSEQ_API_TOKEN` required, any active Logseq graph works):

```bash
export LOGSEQ_API_TOKEN=<token>
uv run pytest tests/integration/test_live_graph.py tests/integration/test_mcp_stdio.py -x -q -m integration
```

- Both commands must exit `0`.
- Live tests provision a unique disposable namespace (`lsmcp-it-*`) via the API, fail if it already exists, and delete it afterwards — no pre-seeded graph or fixture copying needed.
- Journal tests use a randomized future date range, refuse to overwrite existing journal pages, and delete only pages they created.
- `LOGSEQ_TEST_GRAPH_NAME=<name>` makes live tests fail on a different active graph.
- On failure: re-check token and Logseq API status, then run `uv run lsmcp --help`.

"""Failing test stubs for Phase 2 core reads — RED state.

Tests cover READ-01 through READ-06:
  READ-01: get_page deduplicates blocks by UUID
  READ-02: get_page produces correct parent/child nesting
  READ-03: get_page calls API with page name, not UUID
  READ-04: get_block returns a single block by UUID
  READ-05: list_pages filters by namespace prefix
  READ-06: get_references parses linked-references response

All tests import their tools inside the test body so pytest can still
collect all tests even if one import fails.

pytest-asyncio asyncio_mode is "auto" in pyproject.toml — no decorator needed.
"""

import json
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def token_env(monkeypatch):
    monkeypatch.setenv("LOGSEQ_API_TOKEN", "test-token")


def _collect_uuids(blocks: list) -> list[str]:
    """Recursively walk a list of block dicts and return all uuid values found."""
    uuids = []
    for block in blocks:
        if isinstance(block, dict):
            if "uuid" in block:
                uuids.append(block["uuid"])
            children = block.get("children", [])
            if children:
                uuids.extend(_collect_uuids(children))
    return uuids


# ---------------------------------------------------------------------------
# Helpers to build mock context
# ---------------------------------------------------------------------------

def _make_ctx(fake_call):
    """Return an AsyncMock context with the given _call coroutine attached."""
    from logseq_mcp.server import AppContext

    mock_client = AsyncMock()
    mock_client._call = fake_call

    mock_ctx = AsyncMock()
    mock_ctx.request_context.lifespan_context = AppContext(client=mock_client)
    return mock_ctx


# ---------------------------------------------------------------------------
# READ-01: deduplication
# ---------------------------------------------------------------------------

async def test_get_page_no_duplicate_uuids(token_env):
    """get_page must not return the same UUID more than once (READ-01).

    Raw API returns block B at the top level AND as a child of block A —
    replicating a known duplication bug. get_page must deduplicate.
    """
    from logseq_mcp.tools.core import get_page

    # Logseq getPage returns the page entity
    fake_page = {"id": 1, "uuid": "page-uuid", "name": "my-page", "original-name": "my-page"}

    # getPageBlocksTree returns B at top level AND nested under A
    fake_blocks = [
        {
            "id": 10,
            "uuid": "uuid-A",
            "content": "Block A",
            "children": [
                {"id": 20, "uuid": "uuid-B", "content": "Block B", "children": []}
            ],
        },
        # B also appears at top level — the duplication bug
        {"id": 20, "uuid": "uuid-B", "content": "Block B", "children": []},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPage":
            return fake_page
        if method == "logseq.Editor.getPageBlocksTree":
            return fake_blocks
        return None

    mock_ctx = _make_ctx(fake_call)
    result = await get_page(mock_ctx, "my-page")
    data = json.loads(result)

    all_uuids = _collect_uuids(data["blocks"])
    assert len(all_uuids) == len(set(all_uuids)), (
        f"Duplicate UUIDs found: {all_uuids}"
    )


# ---------------------------------------------------------------------------
# READ-02: nesting
# ---------------------------------------------------------------------------

async def test_get_page_nesting_correct(token_env):
    """get_page must return B nested under A, not at the top level (READ-02)."""
    from logseq_mcp.tools.core import get_page

    fake_page = {"id": 1, "uuid": "page-uuid", "name": "my-page", "original-name": "my-page"}

    # Same duplication scenario as READ-01
    fake_blocks = [
        {
            "id": 10,
            "uuid": "uuid-A",
            "content": "Block A",
            "children": [
                {"id": 20, "uuid": "uuid-B", "content": "Block B", "children": []}
            ],
        },
        {"id": 20, "uuid": "uuid-B", "content": "Block B", "children": []},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPage":
            return fake_page
        if method == "logseq.Editor.getPageBlocksTree":
            return fake_blocks
        return None

    mock_ctx = _make_ctx(fake_call)
    result = await get_page(mock_ctx, "my-page")
    data = json.loads(result)

    top_level = data["blocks"]
    top_uuids = [b["uuid"] for b in top_level]

    # Only A at top level — B must NOT appear at top level
    assert len(top_level) == 1, f"Expected 1 top-level block, got {len(top_level)}: {top_uuids}"
    assert top_level[0]["uuid"] == "uuid-A"
    assert "uuid-B" not in top_uuids, "uuid-B must not appear at top level"

    # B must be nested under A
    children = top_level[0].get("children", [])
    child_uuids = [c["uuid"] for c in children]
    assert "uuid-B" in child_uuids, f"uuid-B missing from A's children: {child_uuids}"


# ---------------------------------------------------------------------------
# READ-03: API called with page name
# ---------------------------------------------------------------------------

async def test_get_page_uses_name(token_env):
    """get_page must call getPageBlocksTree with the page name string (READ-03)."""
    from logseq_mcp.tools.core import get_page

    fake_page = {
        "id": 1,
        "uuid": "page-uuid-xyz",
        "name": "my-page",
        "original-name": "my-page",
    }

    calls = []

    async def fake_call(method, *args):
        calls.append((method, args))
        if method == "logseq.Editor.getPage":
            return fake_page
        if method == "logseq.Editor.getPageBlocksTree":
            return []
        return None

    mock_ctx = _make_ctx(fake_call)
    await get_page(mock_ctx, "my-page")

    tree_calls = [(m, a) for m, a in calls if m == "logseq.Editor.getPageBlocksTree"]
    assert len(tree_calls) >= 1, "getPageBlocksTree was never called"

    first_arg = tree_calls[0][1][0]  # first positional arg
    assert first_arg == "my-page", (
        f"Expected getPageBlocksTree to be called with 'my-page', got {first_arg!r}"
    )


# ---------------------------------------------------------------------------
# READ-04: get_block
# ---------------------------------------------------------------------------

async def test_get_block_returns_block(token_env):
    """get_block must return the block dict with uuid and content (READ-04)."""
    from logseq_mcp.tools.core import get_block

    fake_block = {
        "id": 42,
        "uuid": "block-uuid",
        "content": "Hello",
        "children": [],
    }

    async def fake_call(method, *args):
        if method == "logseq.Editor.getBlock":
            return fake_block
        return None

    mock_ctx = _make_ctx(fake_call)
    result = await get_block(mock_ctx, "block-uuid")
    data = json.loads(result)

    assert data["uuid"] == "block-uuid"
    assert data["content"] == "Hello"


# ---------------------------------------------------------------------------
# READ-05: list_pages namespace filter
# ---------------------------------------------------------------------------

async def test_list_pages_namespace_filter(token_env):
    """list_pages(namespace='projects') must exclude pages outside that namespace (READ-05)."""
    from logseq_mcp.tools.core import list_pages

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "projects/alpha", "original-name": "projects/alpha"},
        {"id": 2, "uuid": "u2", "name": "projects/beta", "original-name": "projects/beta"},
        {"id": 3, "uuid": "u3", "name": "daily", "original-name": "daily"},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    result = await list_pages(mock_ctx, namespace="projects")
    data = json.loads(result)["pages"]

    assert len(data) == 2, f"Expected 2 pages, got {len(data)}: {[p['name'] for p in data]}"
    names = [p["name"] for p in data]
    assert "daily" not in names, "'daily' must be excluded when filtering by namespace 'projects'"
    assert all(n.startswith("projects/") for n in names), f"All names must start with 'projects/': {names}"


async def test_list_pages_tolerates_namespace_page_refs(token_env):
    """list_pages must not fail when Logseq returns namespace as a page ref object."""
    from logseq_mcp.tools.core import list_pages

    fake_pages = [
        {
            "id": 2390,
            "uuid": "u-namespace",
            "name": "hls__20240820_research_data_policy_sfb1552_v1/1_1760532126520_0",
            "original-name": "hls__20240820_research_data_policy_sfb1552_v1/1_1760532126520_0",
            "namespace": {"id": 2393},
        },
        {"id": 3, "uuid": "u3", "name": "daily", "original-name": "daily"},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    result = await list_pages(mock_ctx, include_journals=True, limit=10, include_system=True)
    data = json.loads(result)["pages"]

    assert [page["name"] for page in data] == [
        "daily",
        "hls__20240820_research_data_policy_sfb1552_v1/1_1760532126520_0",
    ]

    hidden = json.loads(await list_pages(mock_ctx, include_journals=True, limit=10))["pages"]
    assert [page["name"] for page in hidden] == ["daily"]


# ---------------------------------------------------------------------------
# READ-06: get_references parses linked-references response
# ---------------------------------------------------------------------------

async def test_get_references_parses_response(token_env):
    """get_references must return list of {page, blocks} dicts (READ-06)."""
    from logseq_mcp.tools.core import get_references

    fake_page_dict = {"id": 5, "name": "source-page", "original-name": "source-page"}
    fake_block_dict = {
        "id": 99,
        "uuid": "ref-block-uuid",
        "content": "See [[target-page]]",
        "children": [],
    }

    # Logseq returns [[page_dict, [block_dict, ...]], ...]
    fake_refs = [[fake_page_dict, [fake_block_dict]]]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPageLinkedReferences":
            return fake_refs
        return None

    mock_ctx = _make_ctx(fake_call)
    result = await get_references(mock_ctx, "target-page")
    data = json.loads(result)

    assert data["page"] == "target-page"
    assert data["page_count"] == 1
    assert data["total_pages"] == 1
    assert data["block_count"] == 1
    entry = data["backlinks"][0]
    assert entry["page"] == "source-page"
    assert entry["block_count"] == 1
    assert entry["blocks"] == [{"uuid": "ref-block-uuid", "content": "See [[target-page]]"}]


async def test_get_references_truncates_by_default_and_full_returns_all(token_env):
    from logseq_mcp.tools.core import get_references

    long_content = "x" * 300
    fake_refs = [
        [{"id": i, "name": f"page-{i}", "original-name": f"Page {i}"}, [{"uuid": f"b{i}", "content": long_content}]]
        for i in range(3)
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPageLinkedReferences":
            return fake_refs
        return None

    mock_ctx = _make_ctx(fake_call)
    slim = json.loads(await get_references(mock_ctx, "target"))
    assert slim["page_count"] == 3
    assert slim["content_truncated"] is True
    assert len(slim["backlinks"][0]["blocks"][0]["content"]) == 200

    limited = json.loads(await get_references(mock_ctx, "target", limit=1))
    assert limited["page_count"] == 1
    assert limited["total_pages"] == 3
    assert limited["truncated_pages"] is True

    full = json.loads(await get_references(mock_ctx, "target", full=True))
    assert full["content_truncated"] is False
    assert full["page_count"] == 3
    assert len(full["backlinks"][0]["blocks"][0]["content"]) == 300


# ---------------------------------------------------------------------------
# SEARCH-01 / NS-01: search_pages and list_namespace
# ---------------------------------------------------------------------------

async def test_search_pages_finds_fragment_case_insensitively(token_env):
    """search_pages must match a name fragment anywhere in the full path."""
    from logseq_mcp.tools.core import search_pages

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "worldbuilding/regions/eastern sea",
         "original-name": "Worldbuilding/Regions/Eastern Sea"},
        {"id": 2, "uuid": "u2", "name": "organizations/guilds", "original-name": "Organizations/Guilds"},
        {"id": 3, "uuid": "u3", "name": "daily", "original-name": "Daily", "journal?": True},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await search_pages(mock_ctx, "eastern"))["pages"]

    names = [p["name"] for p in data]
    assert names == ["Worldbuilding/Regions/Eastern Sea"], names


async def test_search_pages_ranks_exact_leaf_match_first(token_env):
    """An exact match on the final path segment outranks a deeper containment match."""
    from logseq_mcp.tools.core import search_pages

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "projects/notes/coastal region",
         "original-name": "Projects/Notes/Coastal Region"},
        {"id": 2, "uuid": "u2", "name": "places/coastal region", "original-name": "Places/Coastal Region"},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await search_pages(mock_ctx, "coastal region"))["pages"]

    assert [p["name"] for p in data] == ["Places/Coastal Region", "Projects/Notes/Coastal Region"]


async def test_search_pages_excludes_journals_by_default(token_env):
    """Journal pages must be excluded unless include_journals=True."""
    from logseq_mcp.tools.core import search_pages

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "notes/alpha-report", "original-name": "Notes/Alpha Report"},
        {"id": 2, "uuid": "u2", "name": "2026-09-10-alpha", "original-name": "2026-09-10-Alpha", "journal?": True},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await search_pages(mock_ctx, "alpha"))["pages"]

    assert [p["name"] for p in data] == ["Notes/Alpha Report"]

    data_all = json.loads(await search_pages(mock_ctx, "alpha", include_journals=True))["pages"]
    assert {p["name"] for p in data_all} == {"Notes/Alpha Report", "2026-09-10-Alpha"}


async def test_search_pages_respects_limit(token_env):
    """limit caps the number of returned matches."""
    from logseq_mcp.tools.core import search_pages

    fake_pages = [
        {"id": i, "uuid": f"u{i}", "name": f"alpha-{i}", "original-name": f"Alpha-{i}"}
        for i in range(5)
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await search_pages(mock_ctx, "alpha", limit=2))["pages"]
    assert len(data) == 2


async def test_search_pages_empty_query_raises(token_env):
    """An empty query must raise an explicit error rather than returning everything."""
    from logseq_mcp.tools.core import search_pages
    from mcp import McpError

    mock_ctx = _make_ctx(lambda *_: None)
    with pytest.raises(McpError, match="query must be a non-empty string"):
        await search_pages(mock_ctx, "   ")


async def test_list_namespace_lists_pages_under_namespace(token_env):
    """list_namespace must delegate to getPagesFromNamespace and return sorted summaries."""
    from logseq_mcp.tools.core import list_namespace

    fake_pages = [
        {"id": 2, "uuid": "u2", "name": "worldbuilding/regions/beta", "original-name": "Worldbuilding/Regions/Beta"},
        {"id": 1, "uuid": "u1", "name": "worldbuilding/regions/alpha", "original-name": "Worldbuilding/Regions/Alpha"},
    ]

    calls = []

    async def fake_call(method, *args):
        calls.append((method, args))
        if method == "logseq.Editor.getPagesFromNamespace":
            assert args[0] == "Worldbuilding/Regions"
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await list_namespace(mock_ctx, "Worldbuilding/Regions"))["pages"]

    assert [p["name"] for p in data] == ["Worldbuilding/Regions/Alpha", "Worldbuilding/Regions/Beta"]
    assert calls[0][0] == "logseq.Editor.getPagesFromNamespace"


async def test_list_namespace_strips_slashes_and_lowercases_lookup(token_env):
    """Leading/trailing slashes are tolerated and lookup passes the cleaned value."""
    from logseq_mcp.tools.core import list_namespace

    received_ns = []

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPagesFromNamespace":
            received_ns.append(args[0])
            return []
        return None

    mock_ctx = _make_ctx(fake_call)
    await list_namespace(mock_ctx, "/Projekte/")
    assert received_ns == ["Projekte"]


async def test_list_namespace_excludes_journals_by_default(token_env):
    """Journal pages under a namespace are excluded unless include_journals=True."""
    from logseq_mcp.tools.core import list_namespace

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "bereich/seite", "original-name": "Bereich/Seite"},
        {"id": 2, "uuid": "u2", "name": "bereich/2026-09-10", "original-name": "Bereich/2026-09-10", "journal?": True},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPagesFromNamespace":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await list_namespace(mock_ctx, "Bereich"))["pages"]
    assert [p["name"] for p in data] == ["Bereich/Seite"]

    data_all = json.loads(await list_namespace(mock_ctx, "Bereich", include_journals=True))["pages"]
    assert {p["name"] for p in data_all} == {"Bereich/Seite", "Bereich/2026-09-10"}


async def test_list_namespace_empty_namespace_raises(token_env):
    """An empty namespace must raise an explicit error."""
    from logseq_mcp.tools.core import list_namespace
    from mcp import McpError

    mock_ctx = _make_ctx(lambda *_: None)
    with pytest.raises(McpError, match="namespace must be a non-empty string"):
        await list_namespace(mock_ctx, "///")


async def test_list_namespace_handles_non_list_response(token_env):
    """A non-list API response must degrade gracefully to an empty list."""
    from logseq_mcp.tools.core import list_namespace

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPagesFromNamespace":
            return None
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await list_namespace(mock_ctx, "Projekte"))
    assert data["pages"] == []
    assert data["count"] == 0


# ---------------------------------------------------------------------------
# NS-TREE: list_namespace_tree
# ---------------------------------------------------------------------------

async def test_list_namespace_tree_returns_hierarchical_structure(token_env):
    """list_namespace_tree must preserve parent→child nesting from the API."""
    from logseq_mcp.tools.core import list_namespace_tree

    fake_tree = [
        {
            "id": 1, "uuid": "u1", "name": "worldbuilding", "original-name": "Worldbuilding",
            "children": [
                {
                    "id": 2, "uuid": "u2", "name": "worldbuilding/regions", "original-name": "Worldbuilding/Regions",
                    "children": [
                        {"id": 3, "uuid": "u3", "name": "worldbuilding/regions/alpha",
                         "original-name": "Worldbuilding/Regions/Alpha", "children": []},
                    ],
                },
                {"id": 4, "uuid": "u4", "name": "worldbuilding/places", "original-name": "Worldbuilding/Places", "children": []},
            ],
        },
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPagesTreeFromNamespace":
            assert args[0] == "Worldbuilding"
            return fake_tree
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await list_namespace_tree(mock_ctx, "Worldbuilding"))

    assert len(data) == 1
    assert data[0]["name"] == "Worldbuilding"
    assert len(data[0]["children"]) == 2
    regions = data[0]["children"][0]
    assert regions["name"] == "Worldbuilding/Regions"
    assert len(regions["children"]) == 1
    assert regions["children"][0]["name"] == "Worldbuilding/Regions/Alpha"
    assert data[0]["children"][1]["name"] == "Worldbuilding/Places"
    assert data[0]["children"][1]["children"] == []


async def test_list_namespace_tree_excludes_journals_by_default(token_env):
    """Journal pages must be excluded unless include_journals=True."""
    from logseq_mcp.tools.core import list_namespace_tree

    fake_tree = [
        {"id": 1, "uuid": "u1", "name": "bereich/seite", "original-name": "Bereich/Seite", "children": []},
        {"id": 2, "uuid": "u2", "name": "bereich/2026-09-10", "original-name": "Bereich/2026-09-10",
         "journal?": True, "children": []},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPagesTreeFromNamespace":
            return fake_tree
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await list_namespace_tree(mock_ctx, "Bereich"))
    assert [node["name"] for node in data] == ["Bereich/Seite"]

    data_all = json.loads(await list_namespace_tree(mock_ctx, "Bereich", include_journals=True))
    assert {node["name"] for node in data_all} == {"Bereich/Seite", "Bereich/2026-09-10"}


async def test_list_namespace_tree_empty_namespace_raises(token_env):
    """An empty namespace must raise an explicit error."""
    from logseq_mcp.tools.core import list_namespace_tree
    from mcp import McpError

    mock_ctx = _make_ctx(lambda *_: None)
    with pytest.raises(McpError, match="namespace must be a non-empty string"):
        await list_namespace_tree(mock_ctx, "///")


async def test_list_namespace_tree_handles_non_list_response(token_env):
    """A non-list API response must degrade gracefully to an empty list."""
    from logseq_mcp.tools.core import list_namespace_tree

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPagesTreeFromNamespace":
            return None
        return None

    mock_ctx = _make_ctx(fake_call)
    data = json.loads(await list_namespace_tree(mock_ctx, "Projekte"))
    assert data == []


async def test_list_namespace_tree_strips_slashes(token_env):
    """Leading/trailing slashes are tolerated."""
    from logseq_mcp.tools.core import list_namespace_tree

    received = []

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPagesTreeFromNamespace":
            received.append(args[0])
            return []
        return None

    mock_ctx = _make_ctx(fake_call)
    await list_namespace_tree(mock_ctx, "/Projekte/")
    assert received == ["Projekte"]


async def test_list_pages_slim_drops_properties(token_env):
    from logseq_mcp.tools.core import list_pages

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "alpha", "original-name": "Alpha",
         "properties": {"status": "active"}},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    full = json.loads(await list_pages(mock_ctx))["pages"]
    slim = json.loads(await list_pages(mock_ctx, slim=True))["pages"]

    assert "properties" in full[0]
    assert "properties" not in slim[0]
    assert slim[0]["name"] == "Alpha"
    assert slim[0]["journal"] is False


async def test_search_pages_slim_drops_properties(token_env):
    from logseq_mcp.tools.core import search_pages

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "alpha", "original-name": "Alpha",
         "properties": {"status": "active"}},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    slim = json.loads(await search_pages(mock_ctx, "alph", slim=True))["pages"]
    assert slim and "properties" not in slim[0]


async def test_search_pages_within_namespace_filters(token_env):
    from logseq_mcp.tools.core import search_pages

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "schauplätze/dorf", "original-name": "Schauplätze/Dorf"},
        {"id": 2, "uuid": "u2", "name": "kreaturen/dorf", "original-name": "Kreaturen/Dorf"},
        {"id": 3, "uuid": "u3", "name": "schauplätzchen", "original-name": "Schauplätzchen"},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getAllPages":
            return fake_pages
        return None

    mock_ctx = _make_ctx(fake_call)
    res = json.loads(await search_pages(mock_ctx, "dorf", within_namespace="schauplätze"))["pages"]
    names = [p["name"] for p in res]
    assert names == ["Schauplätze/Dorf"]
    assert "Kreaturen/Dorf" not in names


async def test_search_pages_hides_system_pages_unless_requested(token_env):
    from logseq_mcp.tools.core import search_pages

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "contents", "original-name": "Contents"},
        {"id": 2, "uuid": "u2", "name": "hls__contents/1", "original-name": "hls__contents/1"},
        {"id": 3, "uuid": "u3", "name": "notes/contents guide", "original-name": "Notes/Contents Guide"},
    ]

    async def fake_call(method, *args):
        return fake_pages

    mock_ctx = _make_ctx(fake_call)
    default = json.loads(await search_pages(mock_ctx, "contents"))["pages"]
    assert [p["name"] for p in default] == ["Notes/Contents Guide"]

    with_system = json.loads(await search_pages(mock_ctx, "contents", include_system=True))["pages"]
    assert {p["name"] for p in with_system} == {"Contents", "hls__contents/1", "Notes/Contents Guide"}


async def test_get_page_depth_max_chars_metadata_and_section(token_env):
    from logseq_mcp.tools.core import get_page

    fake_page = {"id": 1, "uuid": "page-uuid", "name": "my-page", "original-name": "My Page"}
    fake_blocks = [
        {
            "id": 10,
            "uuid": "a",
            "content": "### Konventionen",
            "marker": "TODO",
            "children": [
                {
                    "id": 20,
                    "uuid": "b",
                    "content": "x" * 50,
                    "children": [{"id": 30, "uuid": "c", "content": "deep", "children": []}],
                }
            ],
        },
        {"id": 11, "uuid": "d", "content": "### Andere", "children": []},
    ]

    async def fake_call(method, *args):
        if method == "logseq.Editor.getPage":
            return fake_page
        if method == "logseq.Editor.getPageBlocksTree":
            return fake_blocks
        return None

    mock_ctx = _make_ctx(fake_call)

    shallow = json.loads(await get_page(mock_ctx, "my-page", depth=1, max_chars=5))
    assert shallow["blocks"][0]["content"] == "### K"
    assert shallow["blocks"][0]["children"][0]["children"] == []
    assert shallow["block_count"] == 4

    slim = json.loads(await get_page(mock_ctx, "my-page", metadata=False))
    assert set(slim["blocks"][0].keys()) == {"uuid", "content", "marker", "children"}
    assert "id" not in slim["blocks"][0]
    assert "properties" not in slim["blocks"][0]

    section = json.loads(await get_page(mock_ctx, "my-page", section="### konventionen"))
    assert section["section"] == "Konventionen"
    assert len(section["blocks"]) == 1
    assert section["blocks"][0]["uuid"] == "a"
    assert section["block_count"] == 3

    from mcp import McpError
    with pytest.raises(McpError, match="section not found"):
        await get_page(mock_ctx, "my-page", section="missing")


async def test_list_children_returns_only_immediate_children(token_env):
    from logseq_mcp.tools.core import list_children

    fake_pages = [
        {"id": 1, "uuid": "u1", "name": "schauplätze/splitter", "original-name": "Schauplätze/Splitter"},
        {"id": 2, "uuid": "u2", "name": "schauplätze/splitter/ami", "original-name": "Schauplätze/Splitter/AMI"},
        {"id": 3, "uuid": "u3", "name": "schauplätze/splitter/ami/insel", "original-name": "Schauplätze/Splitter/AMI/Insel"},
        {"id": 4, "uuid": "u4", "name": "schauplätze/anderes", "original-name": "Schauplätze/Anderes"},
        {"id": 5, "uuid": "u5", "name": "2026-01-01", "journal?": True},
    ]

    async def fake_call(method, *args):
        return fake_pages

    mock_ctx = _make_ctx(fake_call)
    out = json.loads(await list_children(mock_ctx, "Schauplätze/Splitter"))
    assert [c["name"] for c in out["children"]] == ["Schauplätze/Splitter/AMI"]
    assert out["count"] == 1

    from mcp import McpError
    with pytest.raises(McpError):
        await list_children(mock_ctx, "   ")

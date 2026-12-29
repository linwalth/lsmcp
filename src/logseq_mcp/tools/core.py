import json
import logging
import re
from typing import Annotated

from mcp import McpError
from mcp.types import ErrorData, INTERNAL_ERROR
from mcp.server.fastmcp import Context
from pydantic import Field

from logseq_mcp.argutil import default_on_none
from logseq_mcp.pageutil import (
    is_system_page as _is_system_page,
    page_summary as _page_summary,
    resolve_page_name_or_journal_date,
    search_rank as _search_rank,
)
from logseq_mcp.server import mcp, AppContext, ANNOT_READ_ONLY
from logseq_mcp.types import BlockEntity, PageEntity, display_name, dump_block, dump_page

logger = logging.getLogger(__name__)


def _err(message: str) -> McpError:
    return McpError(ErrorData(code=INTERNAL_ERROR, message=message))


def _count_blocks(blocks: list[BlockEntity]) -> int:
    total = 0
    for block in blocks:
        total += 1 + _count_blocks(block.children)
    return total


def _dedup_children(children: list[BlockEntity], seen: set[str]) -> list[BlockEntity]:
    filtered: list[BlockEntity] = []
    for child in children:
        if not child.uuid or child.uuid in seen:
            continue
        seen.add(child.uuid)
        child.children = _dedup_children(child.children, seen)
        filtered.append(child)
    return filtered


def _parse_block_tree(raw_blocks: list) -> list[BlockEntity]:
    seen: set[str] = set()
    parsed: list[BlockEntity] = []
    for raw_block in raw_blocks:
        try:
            block = BlockEntity.model_validate(raw_block)
        except Exception:
            continue
        if not block.uuid or block.uuid in seen:
            continue
        seen.add(block.uuid)
        block.children = _dedup_children(block.children, seen)
        parsed.append(block)
    return parsed


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[: max_chars - 1] + "\u2026"


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def health(ctx: Context) -> str:
    """Ping Logseq and return graph name and page count."""
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("health: checking Logseq connectivity")

    graph = await client._call("logseq.App.getCurrentGraph")
    pages = await client._call("logseq.Editor.getAllPages")

    graph_name = graph.get("name", "unknown") if isinstance(graph, dict) else "unknown"
    page_count = len(pages) if isinstance(pages, list) else 0

    return json.dumps({"status": "ok", "graph": graph_name, "page_count": page_count})


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def get_page(
    ctx: Context,
    name: Annotated[str, Field(description="Page name with natural casing (e.g. 'Meeting Notes 2026'). Resolved case-insensitively.")],
    depth: Annotated[int | None, Field(description="Max block nesting depth to include (0 = top-level blocks only, no children; omit = full tree).")] = None,
    max_chars: Annotated[int | None, Field(description="Truncate each block's content to this many chars (omit = full content).")] = None,
    metadata: Annotated[bool, default_on_none(True), Field(description="If false, return compact blocks (uuid, content, children, non-empty properties/marker/priority) without id/page/parent/left/refs/path_refs. Default true.")] = True,
    section: Annotated[str | None, Field(description="Return only the block subtree under the heading whose text matches this label (e.g. 'Konventionen' or '### Konventionen').")] = None,
) -> str:
    """Return a page entity and deduplicated block tree by page name.

    Logseq stores page identities case-insensitively: the canonical `name` is kept
    lowercase as a unique id, while `original-name` preserves the casing used when
    the page was created or last referenced. Pass `name` with natural casing and
    orthography (for example "Meeting Notes 2026"); Logseq resolves it
    case-insensitively. The returned page surfaces the human-readable name rather
    than the lowercased storage slug, so callers should reuse it verbatim instead
    of reintroducing a lowercased reference (which Logseq would adopt as the new
    display name).

    Use `depth` to limit nesting, `max_chars` to truncate block content, and
    `metadata=false` for compact blocks. Pass `section` to return only the subtree
    under a matching heading.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("get_page: fetching page %s", name)

    page = await resolve_page_name_or_journal_date(client, name)
    if page is None:
        raise _err(f"page not found: {name}")
    page_view = dump_page(page)
    page_view["name"] = display_name(page)

    blocks_result = await client._call("logseq.Editor.getPageBlocksTree", page.name or name)
    blocks_raw = blocks_result if isinstance(blocks_result, list) else []
    blocks = _parse_block_tree(blocks_raw)

    dump_opts = {
        "metadata": metadata,
        "max_chars": max_chars,
        "max_depth": depth,
    }

    if section is not None:
        wanted = re.sub(r"^#+\s*", "", section.strip()).lower()
        if not wanted:
            raise _err("section must be a non-empty heading name")
        headings: list[str] = []
        match: BlockEntity | None = None

        def scan(items: list[BlockEntity]) -> None:
            nonlocal match
            for block in items:
                content = (block.content or "").strip()
                if content.startswith("#"):
                    label = re.sub(r"^#+\s*", "", content)
                    headings.append(label)
                    if match is None and (label.lower() == wanted or wanted in label.lower()):
                        match = block
                if match is None and block.children:
                    scan(block.children)

        scan(blocks)
        if match is None:
            available = ", ".join(headings[:40]) or "none"
            raise _err(f"section not found: {section} (available: {available})")
        chosen = match
        return json.dumps({
            "page": page_view,
            "section": re.sub(r"^#+\s*", "", chosen.content or ""),
            "blocks": [dump_block(chosen, **dump_opts)],
            "block_count": _count_blocks([chosen]),
        })

    return json.dumps({
        "page": page_view,
        "blocks": [dump_block(block, **dump_opts) for block in blocks],
        "block_count": _count_blocks(blocks),
    })


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def get_block(
    ctx: Context,
    uuid: Annotated[str, Field(description="Block UUID (not a page name). From get_page/page_outline/etc.")],
    include_children: Annotated[bool, default_on_none(True), Field(description="If true (default), return the block's child subtree too.")] = True,
) -> str:
    """Get a single block by UUID, optionally with its child subtree.

    Returns the block's content, properties, marker, and (by default) recursively
    expanded children. Identify the block by UUID — use `get_page` or
    `page_outline` first to discover UUIDs. Set `include_children=false` for a
    lightweight fetch of just the block itself.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("get_block: %s", uuid)

    opts = {"includeChildren": include_children is not False}
    raw = await client._call("logseq.Editor.getBlock", uuid, opts)
    if raw is None:
        raise _err(f"block not found: {uuid}")

    block = BlockEntity.model_validate(raw)
    return json.dumps(dump_block(block))


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def list_pages(
    ctx: Context,
    namespace: Annotated[str, default_on_none(""), Field(description="Optional namespace PREFIX to filter by (e.g. 'projects' matches 'projects/alpha'). Case-insensitive. Empty = all pages.")] = "",
    include_journals: Annotated[bool, default_on_none(False), Field(description="If true, include journal/day pages. Default false (exclude journals).")] = False,
    limit: Annotated[int, default_on_none(50), Field(description="Max pages to return (alphabetical by storage name). 0 = unlimited. Default 50. NOTE: truncates late-alpha/deep-nested pages.")] = 50,
    slim: Annotated[bool, default_on_none(False), Field(description="If true, drop per-page 'properties' — return only name+journal (lighter).")] = False,
    include_system: Annotated[bool, default_on_none(False), Field(description="If true, include Logseq system/import pages (agents, card, contents, favorites, file, file-path, links, todos, hls__*). Default false.")] = False,
) -> str:
    """List pages, optionally narrowed to a namespace prefix.

    NOTE: this returns AT MOST `limit` pages (default 50) sorted alphabetically by
    the lowercased storage name, so deeply nested or late-alphabetical pages
    (including most namespace pages like "Worldbuilding/...") can be cut off. To
    find a page when you only know a fragment of its name, use `search_pages`
    instead; to list EVERYTHING beneath a namespace without truncation, use
    `list_namespace`.

    `namespace` is a case-insensitive prefix matched against the full page path
    (for example "projects" matches "projects/alpha" and "projects/beta"). Pass
    natural casing; results surface the human-readable page name. Pass
    `slim=True` to drop per-page `properties` and return only name + journal —
    cheaper to scan when you are just browsing for a page name. System/import
    pages are hidden unless `include_system=True`.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("list_pages: namespace=%r limit=%d slim=%s", namespace, limit, slim)

    ns = (namespace or "").strip().strip("/").lower()

    raw = await client._call("logseq.Editor.getAllPages")
    pages_raw = raw if isinstance(raw, list) else []

    pages: list[PageEntity] = []
    for page_raw in pages_raw:
        try:
            page = PageEntity.model_validate(page_raw)
        except Exception:
            continue
        if not page.name:
            continue
        if not include_journals and page.journal:
            continue
        if not include_system and _is_system_page(page.name):
            continue
        if ns:
            name_lower = page.name.lower()
            if name_lower != ns and not name_lower.startswith(ns + "/"):
                continue
        pages.append(page)

    pages.sort(key=lambda page: page.name.lower())
    total_matching = len(pages)
    if limit > 0:
        pages = pages[:limit]
    has_more = limit > 0 and total_matching > len(pages)

    result = [_page_summary(page, slim=slim) for page in pages]
    return json.dumps({
        "pages": result,
        "count": len(result),
        "total_matching": total_matching,
        "has_more": has_more,
    })


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def search_pages(
    ctx: Context,
    query: Annotated[str, Field(description="Fragment of a page name to search for (case-insensitive). Matches both display name and storage slug.")],
    include_journals: Annotated[bool, default_on_none(False), Field(description="If true, include journal pages in results. Default false.")] = False,
    limit: Annotated[int, default_on_none(50), Field(description="Max results. 0 = all matches. Default 50.")] = 50,
    slim: Annotated[bool, default_on_none(False), Field(description="If true, drop per-page 'properties' — lighter results.")] = False,
    within_namespace: Annotated[str, default_on_none(""), Field(description="Restrict matches to pages beneath this namespace (e.g. 'schauplätze'). Empty = search everywhere.")] = "",
    include_system: Annotated[bool, default_on_none(False), Field(description="If true, include Logseq system/import pages (agents, card, contents, favorites, file, file-path, links, todos, hls__*). Default false.")] = False,
) -> str:
    """Find pages by a fragment of their name — the primary way to locate a page
    when you do NOT know its exact full path (for example a nested namespace page
    like "Worldbuilding/Regions/Eastern Sea").

    Matching is case-insensitive and checks BOTH the human-readable name and the
    lowercased storage name, so a query like "eastern" finds the page above and
    returns its FULL path. Results are ranked: an exact match on the page's final
    path segment ranks first, then a segment that contains the query, then matches
    in a parent namespace. Pass `query` with natural casing; `limit=0` returns all
    matches. Pass `slim=True` to drop per-page `properties`. Pass
    `within_namespace="schauplätze"` to restrict matches to pages beneath that
    namespace (handy in large graphs organised by namespaces). Use this BEFORE
    guessing a full page name for `get_page`/`block_append`. System/import pages
    are hidden unless `include_system=True`.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    stripped = (query or "").strip()
    if not stripped:
        raise _err("query must be a non-empty string")
    query_cf = stripped.lower()
    ns_cf = (within_namespace or "").strip().strip("/").lower()

    logger.info("search_pages: query=%r limit=%d slim=%s ns=%r", stripped, limit, slim, ns_cf)

    raw = await client._call("logseq.Editor.getAllPages")
    pages_raw = raw if isinstance(raw, list) else []

    matches: list[PageEntity] = []
    for page_raw in pages_raw:
        try:
            page = PageEntity.model_validate(page_raw)
        except Exception:
            continue
        if not page.name:
            continue
        if not include_journals and page.journal:
            continue
        if not include_system and _is_system_page(page.name):
            continue
        name_lower = page.name.lower()
        if ns_cf and not name_lower.startswith(ns_cf + "/") and name_lower != ns_cf:
            continue
        haystack = (page.name + "\n" + (display_name(page) or "")).lower()
        if query_cf not in haystack:
            continue
        matches.append(page)

    matches.sort(key=lambda page: _search_rank(page, query_cf))
    total_matching = len(matches)
    if limit > 0:
        matches = matches[:limit]
    has_more = limit > 0 and total_matching > len(matches)

    result = [_page_summary(page, slim=slim) for page in matches]
    return json.dumps({
        "pages": result,
        "count": len(result),
        "total_matching": total_matching,
        "has_more": has_more,
    })


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def list_namespace(
    ctx: Context,
    namespace: Annotated[str, Field(description="Namespace path without slashes (e.g. 'projects' or 'worldbuilding/regions'). Case-insensitive.")],
    include_journals: Annotated[bool, default_on_none(False), Field(description="If true, include journal pages. Default false.")] = False,
    limit: Annotated[int, default_on_none(0), Field(description="Cap on results. 0 (default) = all matching pages, no truncation.")] = 0,
) -> str:
    """List every page beneath a namespace, without the alphabetical truncation
    that affects `list_pages`. Use this to browse a hierarchy when you know a
    parent namespace but not the leaf page (for example pass "worldbuilding" to
    see all of "worldbuilding/...", or "worldbuilding/regions" to drill one level
    deeper).

    `namespace` is a top-level or nested namespace path WITHOUT leading or trailing
    slashes (for example "projects" or "worldbuilding/regions"). Resolution is
    case-insensitive. `limit=0` (the default) returns all matching pages; pass a
    positive number to cap the result. If you only know a name fragment and not a
    namespace, use `search_pages` instead.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    ns = (namespace or "").strip().strip("/")
    if not ns:
        raise _err("namespace must be a non-empty string")

    logger.info("list_namespace: namespace=%r limit=%d", ns, limit)

    raw = await client._call("logseq.Editor.getPagesFromNamespace", ns)
    pages_raw = raw if isinstance(raw, list) else []

    pages: list[PageEntity] = []
    for page_raw in pages_raw:
        try:
            page = PageEntity.model_validate(page_raw)
        except Exception:
            continue
        if not page.name:
            continue
        if not include_journals and page.journal:
            continue
        pages.append(page)

    pages.sort(key=lambda page: page.name.lower())
    total_matching = len(pages)
    if limit > 0:
        pages = pages[:limit]
    has_more = limit > 0 and total_matching > len(pages)

    result = [_page_summary(page) for page in pages]
    return json.dumps({
        "pages": result,
        "count": len(result),
        "total_matching": total_matching,
        "has_more": has_more,
    })


def _namespace_tree_node(raw: dict, include_journals: bool) -> dict | None:
    """Build a hierarchical node from a raw getPagesTreeFromNamespace entry."""
    page = PageEntity.model_validate(raw)
    if not page.name:
        return None
    if not include_journals and page.journal:
        return None

    children_raw = raw.get("children", [])
    children = []
    if isinstance(children_raw, list):
        for child_raw in children_raw:
            if isinstance(child_raw, dict):
                child = _namespace_tree_node(child_raw, include_journals)
                if child is not None:
                    children.append(child)

    node = _page_summary(page)
    node["children"] = children
    return node


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def list_namespace_tree(
    ctx: Context,
    namespace: Annotated[str, Field(description="Top-level or nested namespace path without slashes (e.g. 'worldbuilding'). Case-insensitive.")],
    include_journals: Annotated[bool, default_on_none(False), Field(description="If true, include journal pages in the tree. Default false.")] = False,
) -> str:
    """Browse a namespace as a HIERARCHICAL TREE (parents with nested children).

    Unlike `list_namespace` (flat list), this preserves the parent→child structure
    so you can drill into sub-namespaces visually. Use this when you want to
    understand the layout of a namespace before picking a specific page — for
    example passing "worldbuilding" returns a tree showing "worldbuilding/regions/
    ..." with regions' pages nested beneath it.

    `namespace` is a top-level or nested namespace path WITHOUT leading or
    trailing slashes. Resolution is case-insensitive. Journal pages are excluded
    by default; pass `include_journals=True` to include them. If you only need a
    flat list of page names, use `list_namespace` instead.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    ns = (namespace or "").strip().strip("/")
    if not ns:
        raise _err("namespace must be a non-empty string")

    logger.info("list_namespace_tree: namespace=%r", ns)

    raw = await client._call("logseq.Editor.getPagesTreeFromNamespace", ns)
    pages_raw = raw if isinstance(raw, list) else []

    tree = []
    for page_raw in pages_raw:
        if isinstance(page_raw, dict):
            node = _namespace_tree_node(page_raw, include_journals)
            if node is not None:
                tree.append(node)

    return json.dumps(tree)


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def get_references(
    ctx: Context,
    name: Annotated[str, Field(description="Page name whose backlinks to retrieve (natural casing).")],
    limit: Annotated[int, default_on_none(50), Field(description="Max referring pages to return (default 50; 0 = all).")] = 50,
    max_chars: Annotated[int, default_on_none(200), Field(description="Truncate each backlink block's content to this many chars (default 200; 0 = full content).")] = 200,
    full: Annotated[bool, default_on_none(False), Field(description="If true, return all referring pages and untruncated content (overrides limit/max_chars).")] = False,
) -> str:
    """Get backlinks to a page — pages that CONTAIN a wikilink to this page.

    Returns the referring pages and the specific blocks within them that link
    here. Slim by default (max 50 referring pages, block content truncated to 200
    chars); pass `full=True` for everything. For the reverse direction (what does
    THIS page link to?) use `forward_links`. For multi-hop traversal use
    `expand_references`.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("get_references: %s", name)

    raw = await client._call("logseq.Editor.getPageLinkedReferences", name)
    if not isinstance(raw, list):
        return json.dumps({
            "page": name,
            "backlinks": [],
            "page_count": 0,
            "total_pages": 0,
            "block_count": 0,
            "truncated_pages": False,
            "content_truncated": False,
        })

    all_entries: list[dict] = []
    for ref in raw:
        if not isinstance(ref, list) or len(ref) < 2:
            continue
        page_raw, blocks_raw = ref[0], ref[1]
        try:
            page = PageEntity.model_validate(page_raw)
            blocks = [BlockEntity.model_validate(block_raw) for block_raw in (blocks_raw or [])]
        except Exception:
            continue
        all_entries.append({
            "page": display_name(page),
            "blocks": [{"uuid": block.uuid, "content": block.content or ""} for block in blocks],
        })

    full_mode = bool(full)
    lim = 0 if full_mode else limit
    max_chars_value = 0 if full_mode else max_chars
    truncated_pages = lim > 0 and len(all_entries) > lim
    selected = all_entries[:lim] if lim > 0 else all_entries
    total_blocks = sum(len(entry["blocks"]) for entry in all_entries)
    content_truncated = max_chars_value > 0
    backlinks = [
        {
            "page": entry["page"],
            "block_count": len(entry["blocks"]),
            "blocks": [
                {"uuid": b["uuid"], "content": _truncate_text(b["content"], max_chars_value)}
                for b in entry["blocks"]
            ],
        }
        for entry in selected
    ]

    return json.dumps({
        "page": name,
        "backlinks": backlinks,
        "page_count": len(backlinks),
        "total_pages": len(all_entries),
        "block_count": total_blocks,
        "truncated_pages": truncated_pages,
        "content_truncated": content_truncated,
    })


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def list_children(
    ctx: Context,
    name: Annotated[str, Field(description="Parent page/namespace name (natural casing).")],
    include_journals: Annotated[bool, default_on_none(False), Field(description="If true, include journal pages. Default false.")] = False,
    slim: Annotated[bool, default_on_none(False), Field(description="If true, drop per-page properties. Default false.")] = False,
) -> str:
    """List the IMMEDIATE child pages of a page or namespace.

    Returns pages whose name has exactly one more path segment, e.g. for
    'Schauplätze/Splitter/AMI...' its direct children. Cheaper than
    list_namespace/list_namespace_tree for drilling one level down.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    parent = (name or "").strip().strip("/").lower()
    if not parent:
        raise _err("name must be a non-empty string")
    prefix = parent + "/"

    logger.info("list_children: %s", name)

    raw = await client._call("logseq.Editor.getAllPages")
    pages_raw = raw if isinstance(raw, list) else []

    children: list[PageEntity] = []
    for page_raw in pages_raw:
        try:
            page = PageEntity.model_validate(page_raw)
        except Exception:
            continue
        if not page.name:
            continue
        if not include_journals and page.journal:
            continue
        lower = page.name.lower()
        if not lower.startswith(prefix):
            continue
        rest = lower[len(prefix):]
        if rest and "/" not in rest:
            children.append(page)

    children.sort(key=lambda page: page.name.lower())
    result = [_page_summary(page, slim=slim) for page in children]
    return json.dumps({"name": name, "children": result, "count": len(result)})

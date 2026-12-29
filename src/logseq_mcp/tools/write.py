import asyncio
import json
import logging
import os
from datetime import date, datetime, timedelta
from typing import Annotated, Any

from mcp import McpError
from mcp.server.fastmcp import Context
from mcp.types import ErrorData, INTERNAL_ERROR
from pydantic import BaseModel, BeforeValidator, Field, ValidationError, model_validator

from logseq_mcp.argutil import coerce_json_list, coerce_json_object, coerce_json_value, default_on_none
from logseq_mcp.client import LogseqClient
from logseq_mcp.pageutil import (
    detect_journal_name_format,
    format_journal_title,
    parse_iso_date,
    resolve_page_name_or_journal_date,
)
from logseq_mcp.server import (
    AppContext,
    mcp,
    ANNOT_READ_ONLY,
    ANNOT_APPEND,
    ANNOT_UPDATE_IDEMPOTENT,
    ANNOT_DELETE,
    ANNOT_RENAME,
)
from logseq_mcp.types import BlockEntity, PageEntity, display_name, dump_block, dump_page

logger = logging.getLogger(__name__)

SUPPORTED_JOURNAL_PAGE_TITLE_FORMAT = "yyyy-MM-dd"
_READBACK_ATTEMPTS = 24
_READBACK_DELAY_SECONDS = 0.25


def _invalidate_client_cache(client) -> None:
    if isinstance(client, LogseqClient):
        client.invalidate_cache()


def _readback_attempts(client) -> int:
    return _READBACK_ATTEMPTS if isinstance(client, LogseqClient) else 1


def _err(message: str) -> McpError:
    return McpError(ErrorData(code=INTERNAL_ERROR, message=message))


class WriteBlockInput(BaseModel):
    content: str
    properties: dict = Field(default_factory=dict)
    children: list["WriteBlockInput"] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def validate_node(cls, value):
        if not isinstance(value, dict):
            raise TypeError("block payload must be an object")

        content = value.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("block content must be a non-empty string")

        properties = value.get("properties", {})
        if properties is None:
            properties = {}
        if not isinstance(properties, dict):
            raise TypeError("block properties must be a dict")

        children = value.get("children", [])
        if children is None:
            children = []
        if not isinstance(children, list):
            raise TypeError("block children must be a list")
        for child in children:
            if not isinstance(child, (dict, WriteBlockInput)):
                raise TypeError("nested block children must be objects")

        normalized = dict(value)
        normalized["content"] = content
        normalized["properties"] = properties
        normalized["children"] = children
        return normalized


WriteBlockInput.model_rebuild()


UuidArg = Annotated[str, Field(description="UUID of the target block (NOT a page name). Obtain it from get_page/get_block/page_outline.")]
ContentArg = Annotated[str, Field(description="New markdown content for the block. Replaces the entire block body. Do NOT prefix with bullet-point markers (- or *) — every Logseq block is inherently a bullet, so leading dashes render literally.")]
PageNameArg = Annotated[str, Field(description="Target page name with natural casing (e.g. 'Meeting Notes'). Resolved case-insensitively; do NOT lowercase it.")]
BlocksArg = Annotated[list | str | dict, Field(description="Block(s) to insert. Accepts a single string, a single object {content, properties?, children?}, or a list mixing both. Strings become plain blocks; objects allow nesting. Do NOT prefix content with bullet-point markers (- or *) — every Logseq block is inherently a bullet, so leading dashes are redundant and render literally.")]
MovePositionArg = Annotated[str, Field(description="Where to place the moved block relative to target: 'before' (preceding sibling), 'after' (following sibling), or 'child' (becomes a child of target).")]
IsoDateArg = Annotated[str, Field(description="ISO calendar date as yyyy-MM-dd (e.g. '2026-09-22').")]
PropertiesArg = Annotated[dict, BeforeValidator(coerce_json_object), Field(description="Property key/value map.")]
OptionalPropertiesArg = Annotated[dict | None, BeforeValidator(coerce_json_object), Field(description="Optional property key/value map. Omit or null for none.")]
ReturnBlocksArg = Annotated[bool, default_on_none(False), Field(description="If true, include the full page block tree in the response (large). Default false: only counts and new block UUIDs.")]


def _count_blocks(blocks: list[BlockEntity]) -> int:
    total = 0
    for block in blocks:
        total += 1 + _count_blocks(block.children)
    return total


def _parse_block_tree(raw_blocks: list) -> list[BlockEntity]:
    parsed: list[BlockEntity] = []
    for raw in raw_blocks:
        try:
            parsed.append(BlockEntity.model_validate(raw))
        except Exception:
            continue
    return parsed


def _contains_block_uuid(blocks: list[BlockEntity], uuid: str) -> bool:
    for block in blocks:
        if block.uuid == uuid or _contains_block_uuid(block.children, uuid):
            return True
    return False


def _collect_subtree_uuids(block: BlockEntity) -> set[str]:
    uuids = {block.uuid}
    for child in block.children:
        uuids.update(_collect_subtree_uuids(child))
    return uuids


def _collect_all_uuids(blocks: list[BlockEntity]) -> list[str]:
    out: list[str] = []
    for block in blocks:
        if block.uuid:
            out.append(block.uuid)
        if block.children:
            out.extend(_collect_all_uuids(block.children))
    return out


def _find_block_with_parent(
    blocks: list[BlockEntity],
    uuid: str,
    parent_uuid: str | None = None,
) -> tuple[BlockEntity, str | None, list[BlockEntity]] | None:
    for block in blocks:
        if block.uuid == uuid:
            return block, parent_uuid, blocks
        nested = _find_block_with_parent(block.children, uuid, block.uuid)
        if nested is not None:
            return nested
    return None


def _validate_move_position(position: str) -> str:
    if position not in {"before", "after", "child"}:
        raise _err("position must be one of: after, before, child")
    return position


def _today_date() -> date:
    override = os.environ.get("LOGSEQ_MCP_TEST_TODAY", "").strip()
    if override:
        try:
            return date.fromisoformat(override)
        except ValueError as exc:
            raise _err(f"invalid LOGSEQ_MCP_TEST_TODAY: {override}") from exc
    return datetime.now().date()


def _resolve_journal_page_name(
    date_str: str | None = None,
    *,
    page_title_format: str = SUPPORTED_JOURNAL_PAGE_TITLE_FORMAT,
) -> str:
    if page_title_format != SUPPORTED_JOURNAL_PAGE_TITLE_FORMAT:
        raise _err(f"unsupported journal page title format: {page_title_format}")

    if date_str is None:
        journal_date = _today_date()
    else:
        try:
            journal_date = date.fromisoformat(date_str)
        except ValueError as exc:
            raise _err(f"invalid journal date: {date_str}") from exc

    return journal_date.isoformat()


def _move_block_options(position: str) -> dict:
    if position == "before":
        return {"before": True}
    if position == "child":
        return {"children": True}
    return {}


def _verify_block_moved(
    block_tree: list[BlockEntity],
    *,
    moved_uuid: str,
    target_uuid: str,
    position: str,
    subtree_uuids: set[str],
) -> None:
    matches = [uuid for uuid in subtree_uuids if _contains_block_uuid(block_tree, uuid)]
    if len(matches) != len(subtree_uuids):
        raise _err(f"moved subtree lost descendants after move: {moved_uuid}")

    moved_result = _find_block_with_parent(block_tree, moved_uuid)
    target_result = _find_block_with_parent(block_tree, target_uuid)
    if moved_result is None or target_result is None:
        raise _err(f"move verification failed for block: {moved_uuid}")

    moved_block, moved_parent_uuid, moved_siblings = moved_result
    target_block, target_parent_uuid, target_siblings = target_result

    if position == "child":
        if moved_parent_uuid != target_uuid:
            raise _err(f"move verification failed for block: {moved_uuid}")
        return

    if moved_parent_uuid != target_parent_uuid or moved_siblings is not target_siblings:
        raise _err(f"move verification failed for block: {moved_uuid}")

    moved_index = moved_siblings.index(moved_block)
    target_index = target_siblings.index(target_block)
    if position == "before" and moved_index >= target_index:
        raise _err(f"move verification failed for block: {moved_uuid}")
    if position == "after" and moved_index <= target_index:
        raise _err(f"move verification failed for block: {moved_uuid}")


def _is_block_node(value: Any) -> bool:
    if isinstance(value, str):
        return True
    if isinstance(value, dict):
        return isinstance(value.get("content"), str)
    return False


def _looks_like_blocks(value: Any) -> bool:
    if isinstance(value, list):
        return all(_is_block_node(item) for item in value)
    if isinstance(value, dict):
        return isinstance(value.get("content"), str)
    return False


def _normalize_blocks(blocks: None | str | dict | list) -> list[WriteBlockInput]:
    if blocks is None:
        return []

    unwrapped = coerce_json_value(blocks)
    if _looks_like_blocks(unwrapped):
        blocks_val: Any = unwrapped
    elif isinstance(blocks, str) and not isinstance(unwrapped, str):
        raise TypeError("blocks must be strings, objects with a non-empty content string, or lists of them")
    else:
        blocks_val = blocks

    raw_nodes = blocks_val if isinstance(blocks_val, list) else [blocks_val]
    normalized: list[WriteBlockInput] = []

    for node in raw_nodes:
        if isinstance(node, str):
            normalized.append(WriteBlockInput(content=node))
            continue
        if not isinstance(node, dict):
            raise TypeError("blocks must be strings, objects, or lists of them")
        content = node.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("block content must be a non-empty string")
        properties = node.get("properties", {})
        if properties is None:
            properties = {}
        if not isinstance(properties, dict):
            raise TypeError("block properties must be a dict")
        children = _normalize_blocks(node.get("children")) if node.get("children") else []
        normalized.append(WriteBlockInput(content=content, properties=properties, children=children))

    return normalized


def _mutation_options(block: WriteBlockInput) -> dict:
    opts: dict = {}
    if block.properties:
        opts["properties"] = block.properties
    return opts


def _extract_uuid(raw_result, method: str) -> str:
    if not isinstance(raw_result, dict):
        raise _err(f"{method} returned an invalid response")

    uuid = raw_result.get("uuid")
    if not isinstance(uuid, str) or not uuid:
        raise _err(f"{method} did not return a block uuid")

    return uuid


def _to_batch_block(block: WriteBlockInput) -> dict:
    node: dict = {"content": block.content}
    if block.properties:
        node["properties"] = block.properties
    if block.children:
        node["children"] = [_to_batch_block(child) for child in block.children]
    return node


def _count_batch_nodes(nodes: list[dict]) -> int:
    total = 0
    for node in nodes:
        total += 1
        total += _count_batch_nodes(node.get("children", []))
    return total


def _extract_batch_uuids(result: Any) -> list[str]:
    items = result if isinstance(result, list) else ([result] if isinstance(result, dict) else [])
    uuids: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        uid = item.get("uuid") or item.get("block/uuid") or item.get(":block/uuid")
        if isinstance(uid, str) and uid:
            uuids.append(uid)
    return uuids


async def _append_tree_to_page(
    client, page_name: str, blocks: list[WriteBlockInput], *, prepend: bool = False
) -> int:
    if not blocks:
        return 0

    anchor_method = "logseq.Editor.prependBlockInPage" if prepend else "logseq.Editor.appendBlockInPage"
    first = blocks[0]
    result = await client._call(anchor_method, page_name, first.content, _mutation_options(first))
    anchor_uuid = _extract_uuid(result, anchor_method)
    appended = 1

    if first.children:
        batch = [_to_batch_block(child) for child in first.children]
        await client._call("logseq.Editor.insertBatchBlock", anchor_uuid, batch, {"sibling": False})
        appended += _count_batch_nodes(batch)

    if len(blocks) > 1:
        batch = [_to_batch_block(block) for block in blocks[1:]]
        await client._call("logseq.Editor.insertBatchBlock", anchor_uuid, batch, {"sibling": True})
        appended += _count_batch_nodes(batch)

    return appended


async def _append_blocks_with_diff(
    client,
    page_name: str,
    blocks: list[WriteBlockInput],
    *,
    prepend: bool = False,
    before_tree: list[BlockEntity] | None = None,
) -> tuple[int, list[str], list[BlockEntity]]:
    if before_tree is None:
        before_tree = await _get_page_blocks(client, page_name)
    before = set(_collect_all_uuids(before_tree))
    appended = await _append_tree_to_page(client, page_name, blocks, prepend=prepend)
    block_tree = await _get_page_blocks(client, page_name)
    uuids = [uuid for uuid in _collect_all_uuids(block_tree) if uuid not in before]
    return appended, uuids, block_tree


async def _page_id_to_name(client, ref: Any) -> str | None:
    if ref is None:
        return None
    ref_id: int | None = None
    ref_name: str | None = None
    if isinstance(ref, int):
        ref_id = ref
    elif isinstance(ref, dict):
        value = ref.get("id")
        ref_id = value if isinstance(value, int) else None
        name = ref.get("name")
        ref_name = name if isinstance(name, str) and name else None
    else:
        value = getattr(ref, "id", None)
        ref_id = value if isinstance(value, int) else None
        name = getattr(ref, "name", None)
        ref_name = name if isinstance(name, str) and name else None
    if ref_name:
        return ref_name
    if not isinstance(ref_id, int):
        return None
    mapper = getattr(client, "id_to_name_map", None)
    if mapper is None:
        return None
    try:
        mapping = await mapper()
    except Exception:
        return None
    if not isinstance(mapping, dict):
        return None
    name = mapping.get(ref_id)
    return name if isinstance(name, str) and name else None


async def _insert_blocks_at(
    client,
    target: BlockEntity,
    pos: str,
    blocks: list[WriteBlockInput],
) -> tuple[int, list[str], list[BlockEntity] | None]:
    target_uuid = target.uuid
    dest_page_name = await _page_id_to_name(client, target.page)
    before: set[str] | None = None
    if dest_page_name:
        before = set(_collect_all_uuids(await _get_page_blocks(client, dest_page_name)))
    batch = [_to_batch_block(block) for block in blocks]
    if pos == "child":
        opts = {"sibling": False}
    elif pos == "before":
        opts = {"sibling": True, "before": True}
    else:
        opts = {"sibling": True}
    result = await client._call("logseq.Editor.insertBatchBlock", target_uuid, batch, opts)
    inserted = _count_batch_nodes(batch)
    if not dest_page_name or before is None:
        return inserted, _extract_batch_uuids(result), None
    block_tree = await _get_page_blocks(client, dest_page_name)
    diffed = [uuid for uuid in _collect_all_uuids(block_tree) if uuid not in before]
    uuids = diffed if diffed else _extract_batch_uuids(result)
    return inserted, uuids, block_tree


async def _move_block_verified(client, uuid: str, target_uuid: str, pos: str) -> None:
    if pos not in {"before", "after", "child"}:
        raise _err("position must be one of: after, before, child")

    block = await _get_block_or_error(client, uuid)
    target = await _get_block_or_error(client, target_uuid)

    dest_page_name = await _page_id_to_name(client, target.page) or await _page_id_to_name(client, block.page)
    if not dest_page_name:
        raise _err(f"page block tree unavailable for move: {uuid}")

    subtree_uuids = _collect_subtree_uuids(block)

    await client._call("logseq.Editor.moveBlock", uuid, target_uuid, _move_block_options(pos))

    last_error: McpError | None = None
    attempts = _readback_attempts(client)
    for attempt in range(attempts):
        if attempt > 0:
            _invalidate_client_cache(client)
        dest_tree = await _get_page_blocks(client, dest_page_name)
        try:
            _verify_block_moved(
                dest_tree,
                moved_uuid=uuid,
                target_uuid=target_uuid,
                position=pos,
                subtree_uuids=subtree_uuids,
            )
            return
        except McpError as exc:
            last_error = exc
            if attempt < attempts - 1:
                await asyncio.sleep(_READBACK_DELAY_SECONDS)
    assert last_error is not None
    raise last_error


async def _get_page_or_error(client, page_name: str) -> PageEntity:
    raw = await client._call("logseq.Editor.getPage", page_name)
    if raw is None:
        raise _err(f"page not found: {page_name}")
    return PageEntity.model_validate(raw)


async def _get_page_or_none(client, page_name: str) -> PageEntity | None:
    raw = await client._call("logseq.Editor.getPage", page_name)
    if raw is None:
        return None
    try:
        return PageEntity.model_validate(raw)
    except ValidationError as exc:
        raise _err(f"logseq.Editor.getPage returned an invalid response: {exc}") from exc


async def _verify_page_present(client, page_name: str) -> PageEntity:
    page = await _get_page_or_none(client, page_name)
    if page is None:
        raise _err(f"page not found: {page_name}")
    return page


async def _verify_page_absent(client, page_name: str) -> None:
    page = await _get_page_or_none(client, page_name)
    if page is not None:
        raise _err(f"page still exists after delete: {page_name}")


def _is_rpc_error(value: Any) -> bool:
    return not isinstance(value, dict) or bool(value.get("error"))


async def _create_journal_page(client, date_str: str) -> PageEntity:
    created: Any = None
    try:
        created = await client._call("logseq.Editor.createJournalPage", date_str)
    except McpError as exc:
        if "MethodNotExist" not in str(exc):
            raise
    if _is_rpc_error(created):
        created = None
        name_format = await detect_journal_name_format(client)
        parsed = parse_iso_date(date_str)
        natural_title = format_journal_title(parsed) if parsed is not None else None
        if name_format == "iso":
            titles = [date_str]
        elif name_format == "natural":
            titles = [natural_title] if natural_title else [date_str]
        else:
            titles = [title for title in (natural_title, date_str) if title]
        for title in titles:
            try:
                candidate = await client._call(
                    "logseq.Editor.createPage",
                    title,
                    {},
                    {"journal": True, "createFirstBlock": False},
                )
            except McpError:
                candidate = None
            if not _is_rpc_error(candidate):
                created = candidate
                break
        if created is None:
            raise _err(f"failed to create journal page: {date_str}")

    try:
        page = PageEntity.model_validate(created)
    except Exception:
        page = await resolve_page_name_or_journal_date(client, date_str)
    if page is None:
        page = await _get_page_or_none(client, date_str)
    if page is None:
        raise _err(f"failed to create journal page: {date_str}")
    if not page.journal:
        refetched = await resolve_page_name_or_journal_date(client, date_str)
        if refetched is not None and refetched.journal:
            page = refetched
    if not page.journal:
        raise _err(f"resolved page is not a journal page: {date_str}")
    return page


async def _ensure_journal_page(client, page_name: str) -> tuple[PageEntity, bool, list[BlockEntity]]:
    page = await resolve_page_name_or_journal_date(client, page_name)
    created = False

    if page is None:
        page = await _create_journal_page(client, page_name)
        created = True

    if not page.journal:
        refetched = await resolve_page_name_or_journal_date(client, page_name)
        if refetched is not None and refetched.journal:
            page = refetched
    if not page.journal:
        raise _err(f"resolved page is not a journal page: {page_name}")

    lookup_name = page.name or page_name
    block_tree = await _get_page_blocks(client, lookup_name)
    return page, created, block_tree


def _page_matches_name(page: PageEntity, expected_name: str) -> bool:
    if page.name.casefold() == expected_name.casefold():
        return True
    if isinstance(page.original_name, str) and page.original_name == expected_name:
        return True
    return False


def _validate_rename_target(old_name: str, new_name: str) -> None:
    if not isinstance(old_name, str) or not old_name.strip():
        raise _err("old_name must be a non-empty string")
    if not isinstance(new_name, str) or not new_name.strip():
        raise _err("new_name must be a non-empty string")
    if old_name == new_name:
        raise _err("new_name must differ from old_name")


async def _verify_rename_target_available(client, new_name: str) -> None:
    page = await _get_page_or_none(client, new_name)
    if page is not None:
        raise _err(f"page already exists: {new_name}")


async def _get_page_blocks(client, page_name: str) -> list[BlockEntity]:
    raw = await client._call("logseq.Editor.getPageBlocksTree", page_name)
    if not isinstance(raw, list):
        return []
    return _parse_block_tree(raw)


async def _get_block_or_error(client, uuid: str, *, include_children: bool = True) -> BlockEntity:
    raw = await client._call("logseq.Editor.getBlock", uuid, {"includeChildren": include_children})
    if raw is None:
        raise _err(f"block not found: {uuid}")

    try:
        return BlockEntity.model_validate(raw)
    except ValidationError as exc:
        raise _err(f"logseq.Editor.getBlock returned an invalid response: {exc}") from exc


def _normalize_error(exc: Exception) -> McpError:
    if isinstance(exc, McpError):
        return exc
    if isinstance(exc, (ValidationError, ValueError, TypeError)):
        return _err(str(exc))
    raise exc


@mcp.tool(annotations=ANNOT_APPEND)
async def page_create(
    ctx: Context,
    name: Annotated[str, Field(description="New page name with natural casing (e.g. 'Meeting Notes 2026'). Do NOT lowercase — casing becomes the display name.")],
    properties: OptionalPropertiesArg = None,
    blocks: BlocksArg | None = None,
    return_blocks: ReturnBlocksArg = False,
) -> str:
    """Create a new Logseq page with optional properties and initial blocks.

    BLUEPRINT WORKFLOW: before creating a page, call `list_blueprints` to see
    which categories have a structure template, then `get_blueprint` to fetch the
    headed-section layout. Pass that structure (minus placeholder brackets) as
    `blocks` so the new page matches your graph's conventions.

    CONVENTIONS: call `get_conventions` to learn the graph's writing rules before
    composing content.

    NAMESPACE: consult `get_namespace_map` to place the page in the correct
    namespace.

    CASING: match the casing of EXISTING pages in the same namespace. Use
    `search_pages` or `list_namespace` first. When `name` contains uppercase
    letters, the tool automatically renames the freshly created page to itself
    to work around a Logseq API quirk where `createPage` does not set the display
    name (`original_name`).

    Slim response by default (counts + new block UUIDs); pass `return_blocks=True`
    for the full block tree.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("page_create: %s", name)

    try:
        normalized_blocks = _normalize_blocks(blocks)
    except Exception as exc:
        raise _normalize_error(exc)

    coerced_props = coerce_json_value(properties)
    if coerced_props is None:
        page_properties: dict = {}
    elif isinstance(coerced_props, dict):
        page_properties = coerced_props
    else:
        raise _err("page properties must be a dict")

    if await _get_page_or_none(client, name) is not None:
        raise _err(f"page already exists: {name}")

    created = await client._call(
        "logseq.Editor.createPage",
        name,
        page_properties,
        {"createFirstBlock": False},
    )
    if created is None:
        raise _err(f"failed to create page: {name}")

    warning: str | None = None
    if name != name.lower():
        try:
            await client._call("logseq.Editor.renamePage", name, name)
        except Exception:
            warning = f"display-name rename failed; page is stored under the lowercased name '{name.lower()}'"
            logger.warning("post-create rename (display-name fix) failed for %s", name)

    appended_count = await _append_tree_to_page(client, name, normalized_blocks)
    block_tree = await _get_page_blocks(client, name)

    try:
        page = PageEntity.model_validate(created)
    except Exception:
        page = await _get_page_or_error(client, name)

    page_view = dump_page(page)
    page_view["name"] = display_name(page)

    payload: dict = {
        "page": page_view,
        "created": True,
        "appended": appended_count,
        "new_uuids": _collect_all_uuids(block_tree),
        "block_count": _count_blocks(block_tree),
    }
    if return_blocks:
        payload["blocks"] = [dump_block(block) for block in block_tree]
    if warning:
        payload["warning"] = warning
    return json.dumps(payload)


@mcp.tool(annotations=ANNOT_APPEND)
async def block_append(
    ctx: Context,
    page: Annotated[str, Field(description="Existing target page name with natural casing (e.g. 'Meeting Notes'). NOT a journal date — use journal_append for that.")],
    blocks: BlocksArg,
    return_blocks: ReturnBlocksArg = False,
) -> str:
    """Append blocks to an existing page. REQUIRES `page` — it has NO default and
    is never inferred from context.

    Pass `page` with natural casing and orthography (for example "Meeting Notes");
    Logseq resolves page names case-insensitively but preserves the supplied casing
    as the display name, so do not lowercase it.

    Call `get_conventions` before appending narrative content. Slim response by
    default (counts + new block UUIDs); pass `return_blocks=True` for the full
    tree.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("block_append: %s", page)

    try:
        normalized_blocks = _normalize_blocks(blocks)
    except Exception as exc:
        raise _normalize_error(exc)

    await _get_page_or_error(client, page)
    appended_count, new_uuids, block_tree = await _append_blocks_with_diff(client, page, normalized_blocks)

    payload: dict = {
        "page": page,
        "appended": appended_count,
        "new_uuids": new_uuids,
        "block_count": _count_blocks(block_tree),
    }
    if return_blocks:
        payload["blocks"] = [dump_block(block) for block in block_tree]
    return json.dumps(payload)


@mcp.tool(annotations=ANNOT_APPEND)
async def block_prepend(
    ctx: Context,
    page: Annotated[str, Field(description="Existing target page name with natural casing. NOT a journal date — use journal_append for that.")],
    blocks: BlocksArg,
    return_blocks: ReturnBlocksArg = False,
) -> str:
    """Prepend blocks to the TOP of an existing page (above all existing content).

    REQUIRES `page` — it has NO default and is never inferred from context. If
    you intend to write to a journal/day page, call `journal_append` instead.

    Accepts the same block formats as `block_append`. Blocks appear at the top of
    the page in the order supplied, preserving the existing content below. Pass
    `page` with natural casing; do not lowercase it. Slim response by default;
    pass `return_blocks=True` for the full tree.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("block_prepend: %s", page)

    try:
        normalized_blocks = _normalize_blocks(blocks)
    except Exception as exc:
        raise _normalize_error(exc)

    await _get_page_or_error(client, page)
    prepended_count, new_uuids, block_tree = await _append_blocks_with_diff(
        client, page, normalized_blocks, prepend=True
    )

    payload: dict = {
        "page": page,
        "prepended": prepended_count,
        "new_uuids": new_uuids,
        "block_count": _count_blocks(block_tree),
    }
    if return_blocks:
        payload["blocks"] = [dump_block(block) for block in block_tree]
    return json.dumps(payload)


@mcp.tool(annotations=ANNOT_APPEND)
async def block_insert(
    ctx: Context,
    target_uuid: Annotated[str, Field(description="UUID of the reference block.")],
    position: Annotated[str, Field(description="'before', 'after', or 'child'.")],
    blocks: BlocksArg,
    return_blocks: ReturnBlocksArg = False,
) -> str:
    """Insert new block(s) at a specific position relative to an existing block.

    `position` is 'before' or 'after' (siblings) or 'child' (nested under target;
    Logseq places new child blocks at the top of the child list). Accepts the
    same block formats as `block_append`. Use this instead of append+move. Slim
    response by default; pass `return_blocks=True` for the full tree.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("block_insert: %s %s", position, target_uuid)

    if position not in {"before", "after", "child"}:
        raise _err("position must be one of: before, after, child")
    target = await _get_block_or_error(client, target_uuid)
    try:
        normalized = _normalize_blocks(blocks)
    except Exception as exc:
        raise _normalize_error(exc)
    if not normalized:
        raise _err("blocks must contain at least one block")

    inserted, new_uuids, block_tree = await _insert_blocks_at(client, target, position, normalized)
    payload: dict = {
        "ok": True,
        "target_uuid": target_uuid,
        "position": position,
        "inserted": inserted,
        "new_uuids": new_uuids,
    }
    if return_blocks and block_tree is not None:
        payload["blocks"] = [dump_block(block) for block in block_tree]
        payload["block_count"] = _count_blocks(block_tree)
    return json.dumps(payload)


@mcp.tool(annotations=ANNOT_UPDATE_IDEMPOTENT)
async def block_update(ctx: Context, uuid: UuidArg, content: ContentArg) -> str:
    """Overwrite the content of an existing block identified by UUID.

    Replaces the ENTIRE block body with `content` (no append/merge). Use
    `block_append` to add new blocks instead. Performs a readback after the update
    and warns (but still returns) if the stored content diverges.

    Call `get_conventions` before writing narrative content.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("block_update: %s", uuid)

    await client._call("logseq.Editor.updateBlock", uuid, content)
    block = await _get_block_or_error(client, uuid)
    attempts = _readback_attempts(client)
    for attempt in range(attempts - 1):
        if block.content == content:
            break
        await asyncio.sleep(_READBACK_DELAY_SECONDS)
        if attempt == 3:
            await client._call("logseq.Editor.updateBlock", uuid, content)
        _invalidate_client_cache(client)
        block = await _get_block_or_error(client, uuid)
    out: dict = {"uuid": block.uuid, "content": block.content}
    if block.content != content:
        out["warning"] = "readback content differs from requested content (Logseq normalized the markdown); verify with get_block"
        logger.warning("block_update readback mismatch for %s", uuid)
    return json.dumps(out)


@mcp.tool(annotations=ANNOT_DELETE)
async def block_delete(ctx: Context, uuid: UuidArg) -> str:
    """Delete a block and its entire subtree by UUID.

    Permanently removes the block AND all of its child blocks. There is no undo /
    soft-delete — verify the UUID beforehand with `get_block` if unsure.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("block_delete: %s", uuid)

    await _get_block_or_error(client, uuid)
    await client._call("logseq.Editor.removeBlock", uuid)

    return json.dumps({"ok": True, "uuid": uuid})


@mcp.tool(annotations=ANNOT_UPDATE_IDEMPOTENT)
async def page_set_properties(
    ctx: Context,
    page: PageNameArg,
    properties: PropertiesArg,
) -> str:
    """Set (upsert) properties on a page.

    Uses logseq.Editor.upsertBlockProperty and returns a readback via
    getPageProperties. Note: in DB graphs over HTTP, unknown bare keys may be
    namespaced under a plugin ident; prefer existing property idents.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("page_set_properties: %s", page)

    page_entity = await _get_page_or_error(client, page)
    props_raw = coerce_json_value(properties)
    if not isinstance(props_raw, dict):
        raise _err("properties must be a key/value object")
    entries = list(props_raw.items())
    if not entries:
        raise _err("properties must contain at least one key")
    page_uuid = page_entity.uuid
    if not page_uuid:
        raise _err(f"page has no uuid: {page}")

    for key, value in entries:
        await client._call("logseq.Editor.upsertBlockProperty", page_uuid, key, value)
    readback = await client._call("logseq.Editor.getPageProperties", page_uuid)
    return json.dumps({
        "ok": True,
        "page": page,
        "set": [key for key, _ in entries],
        "properties": readback if readback is not None else {},
    })


@mcp.tool(annotations=ANNOT_UPDATE_IDEMPOTENT)
async def block_set_properties(
    ctx: Context,
    uuid: UuidArg,
    properties: OptionalPropertiesArg = None,
    remove: Annotated[list[str] | None, BeforeValidator(coerce_json_list), Field(description="Property keys to remove.")] = None,
) -> str:
    """Set and/or remove properties on a block or page by UUID.

    Upserts via upsertBlockProperty / removeBlockProperty. Returns a readback via
    getBlockProperties.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("block_set_properties: %s", uuid)

    try:
        await _get_block_or_error(client, uuid, include_children=False)
    except McpError as exc:
        # Preserve the node error message for missing blocks.
        if "block not found" in str(exc):
            raise _err(f"block not found: {uuid}") from exc
        raise

    props_raw = coerce_json_value(properties)
    to_set = list(props_raw.items()) if isinstance(props_raw, dict) else []
    to_remove = [key for key in remove if isinstance(key, str) and key] if isinstance(remove, list) else []
    if not to_set and not to_remove:
        raise _err("provide properties and/or remove")

    for key, value in to_set:
        await client._call("logseq.Editor.upsertBlockProperty", uuid, key, value)
    for key in to_remove:
        await client._call("logseq.Editor.removeBlockProperty", uuid, key)
    readback = await client._call("logseq.Editor.getBlockProperties", uuid)
    return json.dumps({
        "ok": True,
        "uuid": uuid,
        "set": [key for key, _ in to_set],
        "removed": to_remove,
        "properties": readback if readback is not None else {},
    })


@mcp.tool(annotations=ANNOT_DELETE)
async def delete_page(ctx: Context, name: PageNameArg) -> str:
    """Delete a page by name. PERMANENT and irreversible.

    Removes the page and all of its blocks. There is no undo / soft-delete /
    trash. Verify the page exists first if uncertain. Pass `name` with natural
    casing; Logseq resolves it case-insensitively.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("delete_page: %s", name)

    await _verify_page_present(client, name)
    await client._call("logseq.Editor.deletePage", name)

    return json.dumps({"ok": True, "name": name})


@mcp.tool(annotations=ANNOT_RENAME)
async def rename_page(
    ctx: Context,
    old_name: Annotated[str, Field(description="Current page name (natural casing). Must already exist.")],
    new_name: Annotated[str, Field(description="Desired new page name with natural casing. Becomes the display name; do NOT lowercase. Must not already exist.")],
) -> str:
    """Rename a page from old_name to new_name.

    Pass `new_name` with natural casing and orthography. Logseq resolves page
    names case-insensitively and adopts the casing of `new_name` as the page's new
    display name, so do NOT lowercase or slugify it.

    NAMESPACE: consult `get_namespace_map` to ensure the new name follows the
    graph's namespace architecture.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("rename_page: %s -> %s", old_name, new_name)

    _validate_rename_target(old_name, new_name)
    await _verify_rename_target_available(client, new_name)
    await client._call("logseq.Editor.renamePage", old_name, new_name)

    page = await _get_page_or_none(client, new_name)
    for attempt in range(_readback_attempts(client) - 1):
        if page is not None:
            break
        await asyncio.sleep(_READBACK_DELAY_SECONDS)
        _invalidate_client_cache(client)
        page = await _get_page_or_none(client, new_name)
    if page is None:
        raise _err(f"page not found: {new_name}")
    out: dict = {"ok": True, "old_name": old_name, "new_name": new_name}
    if page.name.lower() != new_name.lower() and display_name(page) != new_name:
        out["warning"] = f"readback name differs from requested '{new_name}' (stored as '{page.name or display_name(page)}')"
        logger.warning("rename_page readback name mismatch: expected %s", new_name)

    return json.dumps(out)


@mcp.tool(annotations=ANNOT_UPDATE_IDEMPOTENT)
async def move_block(ctx: Context, uuid: UuidArg, target_uuid: UuidArg, position: MovePositionArg) -> str:
    """Move a block (with its subtree) to a new position relative to a target block.

    `position` determines placement relative to `target_uuid`:
    - `"before"` — insert as the preceding sibling of the target.
    - `"after"` — insert as the following sibling of the target.
    - `"child"` — insert as a CHILD of the target (indenting one level deeper).

    The moved block brings its entire child subtree along. May move a block across
    pages (the destination page is determined by the target block's page).
    Verifies the move afterwards.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("move_block: %s %s %s", uuid, position, target_uuid)

    normalized_position = _validate_move_position(position)
    await _move_block_verified(client, uuid, target_uuid, normalized_position)

    return json.dumps({
        "ok": True,
        "uuid": uuid,
        "target_uuid": target_uuid,
        "position": normalized_position,
    })


async def _run_batch_op(client, op: str, args: dict) -> dict:
    if op in {"append", "prepend"}:
        page_name = args.get("page")
        if not isinstance(page_name, str) or not page_name.strip():
            raise _err(f"{op}: page is required")
        blocks = _normalize_blocks(args.get("blocks"))
        if not blocks:
            raise _err(f"{op}: blocks required")
        await _get_page_or_error(client, page_name)
        count, uuids, _tree = await _append_blocks_with_diff(
            client, page_name, blocks, prepend=(op == "prepend")
        )
        return {
            "page": page_name,
            "prepended" if op == "prepend" else "appended": count,
            "new_uuids": uuids,
        }
    if op == "insert":
        target_uuid = args.get("target_uuid")
        pos = args.get("position")
        if not isinstance(target_uuid, str) or not target_uuid.strip():
            raise _err("insert: target_uuid is required")
        if not isinstance(pos, str) or pos not in {"before", "after", "child"}:
            raise _err("insert: position must be before, after, or child")
        target = await _get_block_or_error(client, target_uuid)
        normalized = _normalize_blocks(args.get("blocks"))
        if not normalized:
            raise _err("insert: blocks required")
        inserted, uuids, _tree = await _insert_blocks_at(client, target, pos, normalized)
        return {
            "target_uuid": target_uuid,
            "position": pos,
            "inserted": inserted,
            "new_uuids": uuids,
        }
    if op == "update":
        uuid = args.get("uuid")
        content = args.get("content")
        if not isinstance(uuid, str) or not uuid.strip():
            raise _err("update: uuid is required")
        if not isinstance(content, str):
            raise _err("update: content is required")
        await client._call("logseq.Editor.updateBlock", uuid, content)
        return {"uuid": uuid}
    if op == "delete":
        uuid = args.get("uuid")
        if not isinstance(uuid, str) or not uuid.strip():
            raise _err("delete: uuid is required")
        await _get_block_or_error(client, uuid)
        await client._call("logseq.Editor.removeBlock", uuid)
        return {"uuid": uuid}
    if op == "move":
        uuid = args.get("uuid")
        target_uuid = args.get("target_uuid")
        pos = args.get("position")
        if not isinstance(uuid, str) or not uuid.strip():
            raise _err("move: uuid is required")
        if not isinstance(target_uuid, str) or not target_uuid.strip():
            raise _err("move: target_uuid is required")
        if not isinstance(pos, str):
            raise _err("move: position is required")
        await _move_block_verified(client, uuid, target_uuid, pos)
        return {"uuid": uuid, "target_uuid": target_uuid, "position": pos}
    raise _err(f"unsupported op: {op}")


@mcp.tool(annotations=ANNOT_APPEND)
async def batch_edit(
    ctx: Context,
    ops: Annotated[list[dict], BeforeValidator(coerce_json_list), Field(description="List of edit operations. Each has 'op' plus op-specific fields.")],
) -> str:
    """Apply multiple edits in one call.

    ops: array of {op, ...}. Supported ops: 'append' {page, blocks}, 'prepend'
    {page, blocks}, 'insert' {target_uuid, position, blocks}, 'update' {uuid,
    content}, 'delete' {uuid}, 'move' {uuid, target_uuid, position}. Results per
    op; errors are collected (best-effort, not atomic).
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    logger.info("batch_edit: %d ops", len(ops) if isinstance(ops, list) else 0)

    raw_ops = ops if isinstance(ops, list) else []
    if not raw_ops:
        raise _err("ops must be a non-empty array")
    results: list[dict] = []
    failed = 0
    for index, raw in enumerate(raw_ops):
        if not isinstance(raw, dict) or isinstance(raw, list):
            failed += 1
            results.append({"index": index, "op": "", "ok": False, "error": "op must be an object"})
            continue
        op = str(raw.get("op") or "")
        try:
            result = await _run_batch_op(client, op, raw)
            results.append({"index": index, "op": op, "ok": True, **result})
        except Exception as exc:
            failed += 1
            results.append({"index": index, "op": op, "ok": False, "error": str(exc)})
    return json.dumps({"ok": failed == 0, "failed": failed, "results": results})


@mcp.tool(annotations=ANNOT_UPDATE_IDEMPOTENT)
async def journal_today(ctx: Context) -> str:
    """Get-or-create TODAY'S journal page and return its block tree.

    Creates the journal page for today's date if it does not yet exist, then
    returns the page entity and its current blocks. Takes no arguments. Use
    `journal_append` to add content to a specific date's journal, or
    `journal_range` to read a span of journal days.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    page_name = _resolve_journal_page_name()
    logger.info("journal_today: %s", page_name)

    page, created, block_tree = await _ensure_journal_page(client, page_name)
    return json.dumps({
        "page": dump_page(page),
        "created": created,
        "blocks": [dump_block(block) for block in block_tree],
        "block_count": _count_blocks(block_tree),
    })


_JOURNAL_RANGE_MAX_DAYS = 366


def _parse_journal_date(value: str, *, field: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _err(f"invalid {field}: {value}") from exc


def _iter_inclusive_dates(start: date, end: date, *, max_days: int = _JOURNAL_RANGE_MAX_DAYS) -> list[date]:
    day_count = (end - start).days + 1
    if day_count > max_days:
        raise _err(f"journal range exceeds maximum span of {max_days} days")
    return [start + timedelta(days=i) for i in range(day_count)]


@mcp.tool(annotations=ANNOT_APPEND)
async def journal_append(
    ctx: Context,
    date: IsoDateArg,
    blocks: BlocksArg,
    return_blocks: ReturnBlocksArg = False,
) -> str:
    """Append blocks to a journal page for a given DATE, creating it if needed.

    `date` selects WHICH day's journal to write to (ISO yyyy-MM-dd), unlike
    `block_append` which targets a named page. If the journal page for that date
    does not exist yet, it is created first. Accepts the same block formats as
    `block_append`. Slim response by default; pass `return_blocks=True` for the
    full tree.

    Call `get_conventions` before writing journal content.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    try:
        page_name = _resolve_journal_page_name(date)
        normalized_blocks = _normalize_blocks(blocks)
    except Exception as exc:
        raise _normalize_error(exc)

    logger.info("journal_append: %s", page_name)

    page_entity, _created, before_tree = await _ensure_journal_page(client, page_name)
    lookup_name = page_entity.name or page_name
    appended_count, new_uuids, block_tree = await _append_blocks_with_diff(
        client, lookup_name, normalized_blocks, before_tree=before_tree
    )

    payload: dict = {
        "page": page_name,
        "appended": appended_count,
        "new_uuids": new_uuids,
        "block_count": _count_blocks(block_tree),
    }
    if return_blocks:
        payload["blocks"] = [dump_block(block) for block in block_tree]
    return json.dumps(payload)


@mcp.tool(annotations=ANNOT_READ_ONLY)
async def journal_range(
    ctx: Context,
    start_date: Annotated[str, Field(description="Start date inclusive, ISO yyyy-MM-dd (e.g. '2026-09-01').")],
    end_date: Annotated[str, Field(description="End date inclusive, ISO yyyy-MM-dd (e.g. '2026-09-22'). Must be on or after start_date.")],
) -> str:
    """Return journal entries for all EXISTING journal pages between two dates.

    Iterates every calendar day from `start_date` to `end_date` INCLUSIVE, and
    returns the block trees for days that HAVE a journal page. Days with no
    journal page are skipped (not an error). Range is capped at 366 days.
    Entries are fetched in parallel.
    """
    app_ctx: AppContext = ctx.request_context.lifespan_context
    client = app_ctx.client

    start = _parse_journal_date(start_date, field="start_date")
    end = _parse_journal_date(end_date, field="end_date")

    if start > end:
        raise _err("start_date must be on or before end_date")

    dates = _iter_inclusive_dates(start, end)

    logger.info("journal_range: %s to %s (%d days)", start_date, end_date, len(dates))

    async def _fetch_journal_entry(day_str: str) -> dict | None:
        page = await resolve_page_name_or_journal_date(client, day_str)
        if page is None:
            return None
        if not page.journal:
            raise _err(f"resolved page is not a journal page: {day_str}")
        block_tree = await _get_page_blocks(client, page.name or day_str)
        return {
            "page": dump_page(page),
            "blocks": [dump_block(block) for block in block_tree],
            "block_count": _count_blocks(block_tree),
        }

    coros = [_fetch_journal_entry(day.isoformat()) for day in dates]
    results = await asyncio.gather(*coros, return_exceptions=True)

    entries = []
    for result in results:
        if isinstance(result, Exception):
            raise result
        if result is not None:
            entries.append(result)

    return json.dumps({
        "start_date": start_date,
        "end_date": end_date,
        "days": len(dates),
        "entries": entries,
        "entry_count": len(entries),
    })

"""Pydantic models for Logseq API entities."""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class BlockRef(BaseModel):
    """Reference to a block — appears as either {"id": N} or bare N in API responses."""

    id: int

    @model_validator(mode="before")
    @classmethod
    def coerce_int(cls, v: Any) -> Any:
        if isinstance(v, int):
            return {"id": v}
        return v


class PageRef(BaseModel):
    """Reference to a page — appears as either {"id": N} or bare N in API responses."""

    id: int
    name: str = ""

    @model_validator(mode="before")
    @classmethod
    def coerce_int(cls, v: Any) -> Any:
        if isinstance(v, int):
            return {"id": v}
        return v


class PageEntity(BaseModel):
    """A Logseq page, as returned by getAllPages / getPage."""

    model_config = ConfigDict(populate_by_name=True)

    id: int = 0
    uuid: str = ""
    name: str = ""
    original_name: str = Field("", alias="original-name")
    journal: bool = Field(False, alias="journal?")
    journal_day: int | None = Field(None, alias="journal-day")
    properties: dict = Field(default_factory=dict)
    namespace: str = ""

    @model_validator(mode="before")
    @classmethod
    def coerce_namespace_ref(cls, v: Any) -> Any:
        """Accept namespace values returned as page refs like {'id': N}."""
        if not isinstance(v, dict):
            return v

        v = dict(v)
        if "original-name" not in v and isinstance(v.get("originalName"), str):
            v["original-name"] = v["originalName"]
        if "journal-day" not in v and isinstance(v.get("journalDay"), int):
            v["journal-day"] = v["journalDay"]

        namespace = v.get("namespace")
        if isinstance(namespace, dict):
            v["namespace"] = namespace.get("name", "")
        elif isinstance(namespace, int):
            v["namespace"] = ""
        return v

    @property
    def display_name(self) -> str:
        """Human-readable page name, preserving original casing.

        Logseq stores the canonical `name` lowercased as a unique id and keeps the
        user-supplied spelling in `original-name`. Surface the latter so callers
        show and reuse the intended casing instead of echoing the lowercased slug
        (which Logseq would subsequently adopt as the page's display name).
        """
        return self.original_name or self.name


class BlockEntity(BaseModel):
    """A Logseq block, as returned by getPageBlocksTree / getBlock."""

    model_config = ConfigDict(populate_by_name=True)

    id: int = 0
    uuid: str = ""
    content: str = ""
    format: str = "markdown"
    marker: str | None = None
    priority: str | None = None
    page: PageRef | None = None
    parent: BlockRef | None = None
    left: BlockRef | None = None
    children: list["BlockEntity"] = Field(default_factory=list)
    properties: dict = Field(default_factory=dict)
    refs: list = Field(default_factory=list)
    path_refs: list = Field(default_factory=list, alias="path-refs")
    pre_block: bool = Field(False, alias="pre-block?")

    @model_validator(mode="before")
    @classmethod
    def handle_compact_children(cls, v: Any) -> Any:
        """Normalize compact children [["uuid", value], ...] into minimal blocks."""
        if not isinstance(v, dict):
            return v
        v = dict(v)
        if "path-refs" not in v and isinstance(v.get("pathRefs"), list):
            v["path-refs"] = v["pathRefs"]
        if "pre-block?" not in v and "preBlock" in v:
            v["pre-block?"] = v["preBlock"]
        if "children" in v:
            children = v["children"]
            if isinstance(children, list) and children and isinstance(children[0], list):
                mapped = []
                for pair in children:
                    if not isinstance(pair, list):
                        continue
                    uuid = pair[0] if len(pair) > 0 and isinstance(pair[0], str) else ""
                    value = pair[1] if len(pair) > 1 else None
                    if isinstance(value, str):
                        content = value
                    elif value is None:
                        content = ""
                    elif isinstance(value, (dict, list)):
                        content = ""
                    else:
                        content = str(value)
                    mapped.append({"uuid": uuid, "content": content})
                v["children"] = mapped
        return v


# Required after class definition so self-referential type resolves correctly.
BlockEntity.model_rebuild()


def display_name(page: PageEntity) -> str:
    return page.original_name or page.name or ""


def is_journal(page: PageEntity) -> bool:
    return bool(page.journal)


def dump_page(page: PageEntity) -> dict:
    return page.model_dump(by_alias=False)


def _ref_dump(ref: Any, *, with_name: bool) -> dict | None:
    if ref is None:
        return None
    if isinstance(ref, int):
        return {"id": ref, "name": ""} if with_name else {"id": ref}
    if isinstance(ref, dict):
        rid = ref.get("id", 0)
        if with_name:
            return {"id": rid, "name": ref.get("name") or ""}
        return {"id": rid}
    rid = getattr(ref, "id", 0)
    if with_name:
        return {"id": rid, "name": getattr(ref, "name", "") or ""}
    return {"id": rid}


def dump_block(
    block: BlockEntity,
    *,
    metadata: bool = True,
    max_chars: int | None = None,
    max_depth: int | None = None,
    level: int = 0,
) -> dict:
    content = block.content or ""
    if max_chars is not None and max_chars > 0 and len(content) > max_chars:
        content = content[:max_chars]

    include_children = max_depth is None or level < max_depth
    children = (
        [dump_block(child, metadata=metadata, max_chars=max_chars, max_depth=max_depth, level=level + 1) for child in block.children]
        if include_children
        else []
    )

    if not metadata:
        slim = {"uuid": block.uuid or "", "content": content, "children": children}
        if block.marker:
            slim["marker"] = block.marker
        if block.priority:
            slim["priority"] = block.priority
        if block.properties and len(block.properties):
            slim["properties"] = block.properties
        return slim

    return {
        "id": block.id or 0,
        "uuid": block.uuid or "",
        "content": content,
        "format": block.format or "markdown",
        "marker": block.marker if block.marker is not None else None,
        "priority": block.priority if block.priority is not None else None,
        "page": _ref_dump(block.page, with_name=True),
        "parent": _ref_dump(block.parent, with_name=False),
        "left": _ref_dump(block.left, with_name=False),
        "children": children,
        "properties": block.properties or {},
        "refs": block.refs or [],
        "path_refs": block.path_refs or [],
        "pre_block": bool(block.pre_block),
    }

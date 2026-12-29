import asyncio
import json
import logging
import math
import os
import time

import httpx
from mcp import McpError
from mcp.types import ErrorData, INTERNAL_ERROR

logger = logging.getLogger(__name__)

# Read-only RPCs whose results are safe to memoize for a short TTL.
_CACHEABLE_METHODS = frozenset({
    "logseq.App.getCurrentGraph",
    "logseq.Editor.getAllPages",
    "logseq.Editor.getPage",
    "logseq.Editor.getPageBlocksTree",
    "logseq.Editor.getBlock",
    "logseq.Editor.getPagesFromNamespace",
    "logseq.Editor.getPagesTreeFromNamespace",
    "logseq.Editor.getPageLinkedReferences",
})

# Substrings identifying mutating RPCs.
_WRITE_MARKERS = (
    "createPage", "updateBlock", "removeBlock", "deletePage", "renamePage",
    "moveBlock", "insertBatchBlock", "appendBlockInPage", "prependBlockInPage",
    "insertBlock", "editBlock", "exitEditingMode",
    "upsertBlockProperty", "removeBlockProperty", "upsertProperty", "removeProperty",
)

# Structural page writes invalidate everything (including id->name map);
# content/property writes only invalidate content-dependent reads.
_STRUCTURAL_WRITE_MARKERS = ("createPage", "renamePage", "deletePage")

_CONTENT_CACHED_METHODS = frozenset({
    "logseq.Editor.getPage",
    "logseq.Editor.getPageBlocksTree",
    "logseq.Editor.getBlock",
    "logseq.Editor.getPageLinkedReferences",
})


def _is_write(method: str) -> bool:
    return any(marker in method for marker in _WRITE_MARKERS)


def _is_structural_write(method: str) -> bool:
    return any(marker in method for marker in _STRUCTURAL_WRITE_MARKERS)


def _parse_positive_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


class LogseqClient:
    def __init__(self) -> None:
        self._url = os.environ.get("LOGSEQ_API_URL", "http://127.0.0.1:12315")
        self._token = os.environ.get("LOGSEQ_API_TOKEN")
        if not self._token:
            raise RuntimeError(
                "LOGSEQ_API_TOKEN environment variable is required. "
                "Set it in your MCP client config or shell environment."
            )
        self._sem = asyncio.Semaphore(4)
        self._http: httpx.AsyncClient | None = None
        ttl_raw = os.environ.get("LOGSEQ_CACHE_TTL_SECONDS", "60")
        try:
            ttl = float(ttl_raw)
        except (TypeError, ValueError):
            ttl = 60.0
        self._cache_ttl = ttl if math.isfinite(ttl) and ttl > 0 else 0.0
        self._cache: dict[tuple, tuple[float, object]] = {}
        # id->name map is expensive to rebuild (all pages) and only changes on
        # structural page writes, so keep it longer than the regular read cache.
        self._name_cache_ttl = max(self._cache_ttl, 300.0) if self._cache_ttl > 0 else 0.0
        self._name_cache: tuple[float, dict[int, str]] | None = None

    async def __aenter__(self) -> "LogseqClient":
        timeout = _parse_positive_float("LOGSEQ_API_TIMEOUT", 30.0)
        limits = httpx.Limits(
            max_keepalive_connections=20,
            max_connections=50,
            keepalive_expiry=30.0,
        )
        self._http = httpx.AsyncClient(timeout=timeout, limits=limits)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._http:
            await self._http.aclose()
            self._http = None
        self._cache.clear()
        self._name_cache = None

    def invalidate_cache(self) -> None:
        self._cache.clear()
        self._name_cache = None

    def _invalidate_for_write(self, method: str) -> None:
        if _is_structural_write(method):
            self._cache.clear()
            self._name_cache = None
            return
        for key in list(self._cache.keys()):
            if key[0] in _CONTENT_CACHED_METHODS:
                del self._cache[key]

    def _cache_key(self, method: str, args: tuple) -> tuple:
        return (method, json.dumps(args, default=str, sort_keys=True))

    async def _call(self, method: str, *args: object) -> object:
        assert self._http is not None, "LogseqClient must be used as async context manager"

        cacheable = bool(self._cache_ttl) and method in _CACHEABLE_METHODS
        key: tuple = ()
        if _is_write(method):
            self._invalidate_for_write(method)
        elif cacheable:
            key = self._cache_key(method, args)
            entry = self._cache.get(key)
            if entry is not None and entry[0] > time.monotonic():
                logger.debug("cache hit %s", method)
                return entry[1]

        payload = {"method": method, "args": list(args)}
        headers = {"Authorization": f"Bearer {self._token}"}
        backoff = 0.1
        last_err: Exception | None = None
        saw_transport_failure = False
        # Only retry idempotent (read) calls. Replaying a write after a 5xx or a
        # timeout could duplicate blocks (createPage/appendBlockInPage/...).
        max_attempts = 1 if _is_write(method) else 4

        async with self._sem:
            for attempt in range(max_attempts):
                if attempt > 0:
                    logger.debug("Retry %d for %s (backoff %.1fs)", attempt, method, backoff)
                    await asyncio.sleep(backoff)
                    backoff *= 2
                try:
                    resp = await self._http.post(
                        f"{self._url}/api",
                        json=payload,
                        headers=headers,
                    )
                except httpx.TransportError as e:
                    last_err = e
                    saw_transport_failure = True
                    logger.debug("Transport error on %s: %s", method, e)
                    continue
                if resp.status_code >= 500:
                    last_err = Exception(
                        f"Logseq API error {resp.status_code}: {resp.text}"
                    )
                    continue
                if resp.status_code != 200:
                    raise McpError(
                        ErrorData(
                            code=INTERNAL_ERROR,
                            message=f"Logseq API error {resp.status_code}: {resp.text}",
                        )
                    )
                logger.debug("OK %s -> %d", method, resp.status_code)
                result = resp.json()
                if isinstance(result, dict) and isinstance(result.get("error"), str):
                    raise McpError(
                        ErrorData(
                            code=INTERNAL_ERROR,
                            message=f"Logseq API error in {method}: {result['error']}",
                        )
                    )

                if cacheable:
                    self._cache[key] = (time.monotonic() + self._cache_ttl, result)

                return result

        if saw_transport_failure:
            raise McpError(
                ErrorData(
                    code=INTERNAL_ERROR,
                    message=f"Logseq is not running or unreachable at {self._url}",
                )
            )
        raise McpError(
            ErrorData(code=INTERNAL_ERROR, message=str(last_err))
        )

    async def id_to_name_map(self) -> dict[int, str]:
        if self._name_cache and self._name_cache[0] > time.monotonic():
            return self._name_cache[1]
        raw = await self._call("logseq.Editor.getAllPages")
        pages_raw = raw if isinstance(raw, list) else []
        mapping: dict[int, str] = {}
        for page in pages_raw:
            if not isinstance(page, dict):
                continue
            page_id = page.get("id")
            name = page.get("name")
            if isinstance(page_id, int) and isinstance(name, str) and name:
                original = page.get("original-name") or page.get("originalName")
                mapping[page_id] = original if isinstance(original, str) and original else name
        if self._name_cache_ttl > 0:
            self._name_cache = (time.monotonic() + self._name_cache_ttl, mapping)
        return mapping

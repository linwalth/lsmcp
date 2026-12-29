"""Tests for LogseqClient TTL cache + write invalidation + pool."""

import httpx
import pytest


@pytest.fixture
def token_env(monkeypatch):
    monkeypatch.setenv("LOGSEQ_API_TOKEN", "test-token")


async def test_cache_hit_avoids_second_call(token_env):
    from logseq_mcp.client import LogseqClient

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"result": "ok"})

    client = LogseqClient()
    async with client:
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
        r1 = await client._call("logseq.Editor.getAllPages")
        r2 = await client._call("logseq.Editor.getAllPages")

    assert r1 == {"result": "ok"}
    assert r2 == {"result": "ok"}
    assert len(calls) == 1  # second served from cache


async def test_content_write_invalidates_content_cache_only(token_env):
    from logseq_mcp.client import LogseqClient

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"result": "ok"})

    client = LogseqClient()
    async with client:
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
        await client._call("logseq.Editor.getAllPages")  # 1
        await client._call("logseq.Editor.getPage", "p")  # 2
        await client._call("logseq.Editor.appendBlockInPage", "page", "content")  # 3 content write
        await client._call("logseq.Editor.getAllPages")  # cached: survives content writes (4th not sent)
        await client._call("logseq.Editor.getPage", "p")  # invalidated -> 4

    assert len(calls) == 4


async def test_structural_write_invalidates_all_cache(token_env):
    from logseq_mcp.client import LogseqClient

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"result": "ok"})

    client = LogseqClient()
    async with client:
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
        await client._call("logseq.Editor.getAllPages")  # 1
        await client._call("logseq.Editor.getAllPages")  # cached
        await client._call("logseq.Editor.createPage", "p", {}, {"createFirstBlock": False})  # 2 structural write
        await client._call("logseq.Editor.getAllPages")  # 3

    assert len(calls) == 3


async def test_write_is_not_retried(token_env):
    import asyncio
    import httpx
    from unittest.mock import AsyncMock, patch

    from logseq_mcp.client import LogseqClient

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="unavailable")

    client = LogseqClient()
    with patch("asyncio.sleep", new_callable=AsyncMock):
        async with client:
            client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
            try:
                await client._call("logseq.Editor.appendBlockInPage", "page", "content")
            except Exception:
                pass

    assert calls == 1


async def test_non_cacheable_not_cached(token_env):
    from logseq_mcp.client import LogseqClient

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"result": "ok"})

    client = LogseqClient()
    async with client:
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
        await client._call("logseq.Editor.someUncachedThing")
        await client._call("logseq.Editor.someUncachedThing")

    assert len(calls) == 2


async def test_cache_disabled_when_ttl_zero(token_env, monkeypatch):
    monkeypatch.setenv("LOGSEQ_CACHE_TTL_SECONDS", "0")
    from logseq_mcp.client import LogseqClient

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"result": "ok"})

    client = LogseqClient()
    assert client._cache_ttl == 0.0
    async with client:
        client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=10.0)
        await client._call("logseq.Editor.getAllPages")
        await client._call("logseq.Editor.getAllPages")

    assert len(calls) == 2

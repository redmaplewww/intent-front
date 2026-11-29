import asyncio
import os

import httpx
import pytest

from intent_front.llm import async_client
from intent_front.server import create_app


def test_create_app_with_ipv6_no_proxy_preserves_proxy_routes(tmp_path, monkeypatch):
    bypass = "localhost,127.0.0.1,::1/128"
    for key in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", bypass)
    for key in ("HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(key, "http://127.0.0.1:7890")
    before = os.environ.copy()

    async def check():
        app = create_app(tmp_path)
        try:
            async with async_client() as client:
                for url in ("http://localhost", "http://127.0.0.1", "http://[::1]"):
                    assert client._transport_for_url(httpx.URL(url)) is client._transport
                for scheme in ("http", "https"):
                    url = httpx.URL(f"{scheme}://example.org")
                    assert client._transport_for_url(url) is not client._transport
        finally:
            await app.state.service.close()

    asyncio.run(check())
    assert os.environ.copy() == before


def test_invalid_url_retry_fallback_and_restoration(monkeypatch):
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "::1/128")
    calls = []
    sentinel = object()

    def constructor(**kwargs):
        calls.append((os.environ["NO_PROXY"], kwargs))
        if kwargs.get("trust_env") is False:
            return sentinel
        raise httpx.InvalidURL("invalid environment proxy")

    monkeypatch.setattr(httpx, "AsyncClient", constructor)
    assert async_client(timeout=3) is sentinel
    assert calls == [
        ("::1/128", {"timeout": 3}),
        ("::1", {"timeout": 3}),
        ("::1", {"timeout": 3, "trust_env": False}),
    ]
    assert os.environ["NO_PROXY"] == "::1/128"

    monkeypatch.setenv("NO_PROXY", "localhost")
    with pytest.raises(httpx.InvalidURL):
        async_client()
    assert len(calls) == 4

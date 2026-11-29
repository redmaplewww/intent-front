import asyncio
from pathlib import Path
import sys

import httpx
import pytest

from intent_front.backends import AdapterRouter
from intent_front.config import SettingsStore
from intent_front.llm import FrontModel
from intent_front.models import IntentBrief


def request():
    return IntentBrief(session_id="session",intent_version=1,mode="draft",goal="draft")


@pytest.mark.parametrize("kind", ["http_webhook", "openai_compat_agent", "mock"])
def test_stop_keeps_original_owner(tmp_path, monkeypatch, kind):
    async def scenario():
        started, ended = asyncio.Event(), asyncio.Event()
        callbacks = []
        async def handler(req):
            if req.url.path == "/cancel":
                callbacks.append(req.headers["X-Intent-Run"])
                return httpx.Response(200)
            started.set()
            try:
                await asyncio.Future()
            finally:
                ended.set()
        transport = httpx.MockTransport(handler)
        client = httpx.AsyncClient
        monkeypatch.setattr(httpx,"AsyncClient",lambda **kw: client(**kw,transport=transport))
        store = SettingsStore(tmp_path)
        store.update({"backend_adapter":kind,"backend_webhook_url":"https://test/start",
                      "backend_interrupt_url":"https://test/cancel"})
        router = AdapterRouter(store,tmp_path)
        run = await router.submit(request())
        events = router.events(run)
        assert (await anext(events)).kind == "progress"
        if kind != "mock":
            await asyncio.wait_for(started.wait(),1)
        store.update({"backend_adapter":"cli_command"})
        assert await router.interrupt(run)
        assert [e async for e in events] == []
        assert not router.owners
        if kind != "mock":
            assert ended.is_set()
        if kind == "http_webhook":
            assert callbacks == [run.run_id]
        await router.close()
    asyncio.run(scenario())


def test_credential_bridge_auto_fallback(tmp_path, monkeypatch):
    import json
    bridge = tmp_path / "stub_bridge.py"
    # Only check the interface: do not access an installed vault in the test suite.
    bridge.write_text(
        "import json,sys\nassert sys.argv[1:3]==['inject','fixture']\n"
        "assert 'INTENT_VAULT_KEY' in sys.argv and 'INTENT_VAULT_ENDPOINT' in sys.argv\n"
        "assert json.load(sys.stdin)['request']['model']=='test-model'\n"
        "print('INTENT_RESPONSE '+json.dumps({'content':'OK'}))",encoding="utf8")
    monkeypatch.setenv("FAMILIAR_TWIN_CLI",str(bridge))
    monkeypatch.setenv("INTENT_VAULT_ENTRY","fixture")
    monkeypatch.delenv("INTENT_LLM_API_KEY",raising=False)
    monkeypatch.chdir(tmp_path)
    async def scenario():
        store = SettingsStore(tmp_path)
        store.update({"llm_model":"test-model"})
        model = FrontModel(store)
        try:
            assert (await model.probe())["ok"]
            monkeypatch.setenv("INTENT_VAULT_CLI", str(tmp_path / "missing.py"))
            monkeypatch.setenv("INTENT_VAULT_ENTRY", "env-fallback")
            monkeypatch.setenv("INTENT_BACKEND_REUSE_HOST_SESSION", "false")
            loaded = SettingsStore(tmp_path)
            assert loaded.get().llm_vault_entry == "env-fallback"
            assert not loaded.get().backend_reuse_host_session
            loaded.update({"llm_vault_cli":str(bridge), "llm_vault_entry":"fixture",
                           "backend_reuse_host_session":True})
            assert SettingsStore(tmp_path).get().backend_reuse_host_session
            assert (await model.probe())["ok"]
        finally:
            await model.close()
    asyncio.run(scenario())

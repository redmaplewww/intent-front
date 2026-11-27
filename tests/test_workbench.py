import asyncio
import ast
import json
from pathlib import Path
import socket

import httpx
import pytest
import uvicorn

from intent_front.config import SettingsStore
from intent_front.server import create_app


def test_settings_layers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path(".env").write_text("INTENT_LLM_MODEL=dotenv\nINTENT_BACKEND_TIMEOUT=20", encoding="utf8")
    monkeypatch.setenv("INTENT_LLM_MODEL", "environment")
    store = SettingsStore(tmp_path)
    assert store.get().llm_model == "environment" and store.get().backend_timeout == 20
    store.update({"llm_model": "edited", "llm_api_key": "front-test", "backend_token": "hook-test"})
    public = store.update({"llm_api_key": ""}).public()
    assert public["has_api_key"] and public["backend_has_token"]
    assert store.get().llm_api_key.get_secret_value() == "front-test"
    assert "front-test" not in json.dumps(public) + store.path.read_text("utf8")
    assert "hook-test" not in json.dumps(public) + store.path.read_text("utf8")
    store.path.write_text('{"llm_model":"hot"}', encoding="utf8")
    assert store.get().llm_model == "hot"


def test_standalone_imports():
    package = Path(__file__).resolve().parents[1]
    for file in package.rglob("*.py"):
        for stmt in ast.walk(ast.parse(file.read_text("utf-8-sig"))):
            if isinstance(stmt, ast.ImportFrom):
                assert (stmt.module or "").split(".")[0] != "familiar"
            if isinstance(stmt, ast.Import):
                assert all(alias.name.split(".")[0] != "familiar" for alias in stmt.names)


def test_merge_and_stop(tmp_path):
    async def scenario():
        app = create_app(tmp_path)
        svc = app.state.service
        svc.llm.store.update({"llm_provider": "demo"})
        session = svc.create()
        entered = asyncio.Event()
        release = asyncio.Event()
        contexts = []
        original = svc.llm.infer

        async def infer(stage, context, schema):
            contexts.append(context)
            entered.set()
            await release.wait()
            return await original(stage, context, schema)

        svc.llm.infer = infer
        try:
            a = svc.receive(session, "先聊聊，交接单要清楚")
            await entered.wait()
            b = svc.receive(session, "每行保留负责人")
            assert a.status == "merged"
            release.set()
            assert await svc.turns[session.session_id][1] == "replied"
            assert [m["msg_id"] for m in contexts[-1]["pending_user_messages"]] == [a.msg_id, b.msg_id]
            assert a.status == b.status == "replied"
            assert len([m for m in session.messages if m.role == "assistant"]) == 1
            release.clear()
            c = svc.receive(session, "补充甲")
            d = svc.receive(session, "补充乙")
            await svc.stop(session)
            assert c.status == d.status == "interrupted"
        finally:
            await svc.close()

    asyncio.run(scenario())


def test_http_and_two_sse_clients(tmp_path):
    async def scenario():
        app = create_app(tmp_path, token="test-only")
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=2))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                await asyncio.sleep(.01)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                assert "意图协作" in (await client.get("/")).text
                assert (await client.get("/health")).status_code == 200
                api = "/v1/intent-front"
                assert (await client.get(api + "/settings")).status_code == 401
                client.headers["X-Familiar-Token"] = "test-only"
                assert (await client.get(api + "/settings")).is_success
                del client.headers["X-Familiar-Token"]
                client.headers["X-Intent-Token"] = "test-only"
                changed = await client.put(api + "/settings", json={"llm_provider":"demo","backend_adapter":"mock"})
                assert changed.json()["llm_provider"] == "demo"
                for endpoint in ["test-llm","test-backend"]:
                    assert (await client.post(api + "/settings/" + endpoint)).json()["ok"]
                scope = (await client.post(api+"/scopes/draft",json={"scope_id":"fab","title":"Fab","text":"检查批次"})).json()
                assert (await client.put(api+"/scopes/fab",json=scope)).is_success
                sid = (await client.post(api+"/sessions",json={"scope_id":"fab"})).json()["session_id"]
                session = api+"/sessions/"+sid
                assert (await client.post(session+"/docs",json={"title":"例","text":"复核"})).is_success

                async def first(after):
                    async with client.stream("GET",session+f"/events?after={after}") as stream:
                        async for line in stream.aiter_lines():
                            if line.startswith("data: "):
                                return json.loads(line[6:])

                readers = [asyncio.create_task(first(0)) for _ in range(2)]
                async def subscribed():
                    while len(app.state.service.subscribers.get(sid, ())) != 2:
                        await asyncio.sleep(.005)
                await asyncio.wait_for(subscribed(), 2)
                receipt = await client.post(session+"/messages", json={"text":"生成清单","client_msg_id":"1"})
                assert receipt.status_code == 202
                frames = await asyncio.wait_for(asyncio.gather(*readers), 2)
                assert frames[0] == frames[1] and frames[0]["kind"] == "message.received"
                assert (await asyncio.wait_for(first(frames[0]["seq"]), 2))["seq"] == frames[0]["seq"]+1
                for _ in range(200):
                    snapshot = (await client.get(session)).json()
                    if snapshot["current_artifact"]:
                        break
                    await asyncio.sleep(.01)
                assert "生成清单" in snapshot["current_artifact"]["artifact_content"]
                assert snapshot["ledger"]["confirmed"] and snapshot["runs"][-1]["status"] == "completed"
                assert (await client.get(api+"/sessions")).json()[0]["session_id"] == sid
                async def unsubscribed():
                    while app.state.service.subscribers:
                        await asyncio.sleep(.01)
                await asyncio.wait_for(unsubscribed(), 2)
        finally:
            server.should_exit = True
            await task
            sock.close()

    asyncio.run(scenario())

import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx
import pytest

from intent_front.backends import create_adapter, probe_backend, REGISTRY
from intent_front.backends.base import ExecutorReply, _resolve_artifact_content
from intent_front.config import AppSettings, SettingsStore
from intent_front.llm import FrontModel
from intent_front.models import IntentBrief


def brief(version=1):
    return IntentBrief(session_id="s", intent_version=version, supersedes_version=version-1 or None,
                       mode="execute", goal="做一张表")


async def deliver(adapter, version=1):
    run = await adapter.submit(brief(version))
    events = [e async for e in adapter.events(run)]
    assert any(e.kind == "progress" for e in events)
    assert events[-1].kind == "artifact_ready", events
    return events


def test_file_bounds(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (tmp_path / "secret.html").write_text("outside")
    hidden = root / ".archived"
    hidden.mkdir()
    (hidden / "old.html").write_text("old")
    def resolve(content):
        return _resolve_artifact_content(root, ExecutorReply(kind="artifact_ready",summary="",content=content,question=""))
    for text in ["../secret.html", str(tmp_path / "secret.html"), ".archived/old.html"]:
        assert resolve(text) == text
    (root/"big.html").write_bytes(b"x" * (512*1024+1))
    assert resolve("") == ""
    (root/"page.html").write_text("<html>ok</html>")
    assert resolve("page.html") == "<html>ok</html>"


@pytest.mark.parametrize("kind", sorted(REGISTRY))
def test_probe_offline(kind, tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr("intent_front.backends.find_spec", lambda name: True)
        settings = AppSettings(backend_adapter=kind,backend_cli_path=sys.executable,
                               backend_base_url="",backend_webhook_url="")
        adapter = create_adapter(settings,tmp_path)
        result = await probe_backend(settings)
        assert result["ok"] == (kind not in {"http_webhook","openai_compat_agent"})
        await adapter.close()
    asyncio.run(scenario())


def test_cli_progress_and_child_cleanup(tmp_path):
    async def scenario():
        script = tmp_path / "worker.py"
        script.write_text("import os,json,sys,pathlib\nb=json.load(sys.stdin)\nassert b==json.loads(pathlib.Path(os.environ['INTENT_BRIEF_FILE']).read_bytes())\nprint('working',flush=True)\npathlib.Path('result.md').write_text('done')\n")
        settings = AppSettings(backend_adapter="cli_command",backend_command=[sys.executable,str(script)])
        adapter = create_adapter(settings,tmp_path)
        events = await deliver(adapter)
        assert events[-1].artifact_content == "done" and "working" in [e.summary for e in events]
        script.write_text("import sys,time\nsys.stdin.read()\nprint('waiting',flush=True)\ntime.sleep(120)")
        for close in (False, True):
            run = await adapter.submit(brief())
            stream = adapter.events(run)
            await anext(stream)
            assert (await anext(stream)).summary == "waiting"
            if close:
                await asyncio.wait_for(adapter.close(), 8)
            else:
                assert await asyncio.wait_for(adapter.interrupt(run), 8)
            assert [e async for e in stream] == []
        assert not adapter.jobs
    asyncio.run(scenario())


def test_claude_stream_and_resume(tmp_path, monkeypatch):
    from intent_front.backends.claude_code import ClaudeAdapter
    calls = []
    async def fake_lines(self, job, args, prompt):
        calls.append(args)
        for item in [{"type":"system","subtype":"init","session_id":"persistent"},
                     {"type":"assistant","message":{"content":[{"type":"tool_use","name":"Write"}]}},
                     {"type":"result","result":"page.html"}]:
            (job.cwd/"page.html").write_text("<html>Claude</html>")
            yield json.dumps(item)
    monkeypatch.setattr(ClaudeAdapter,"lines",fake_lines)
    async def scenario():
        adapter = create_adapter(AppSettings(backend_adapter="claude_code"),tmp_path)
        assert (await deliver(adapter))[-1].artifact_content.startswith("<html")
        assert "Write" in [e.summary for e in await deliver(adapter,2)]
        assert calls[-1][-2:] == ["--resume","persistent"]
        project = tmp_path / "project"
        project.mkdir()
        run = await adapter.submit(brief(3), target_workspace=project, target_host_session_id="external")
        job = adapter.jobs[run.run_id]
        assert job.cwd == project
        assert [event async for event in adapter.events(run)][-1].artifact_content.startswith("<html")
        assert calls[-1][-2:] == ["--resume","external"]
        assert (job.directory / ".claude-session.json").is_file()
        assert list(project.iterdir()) == [project / "page.html"]
        await adapter.close()
    asyncio.run(scenario())


def test_codex_binding_and_interrupt(tmp_path, monkeypatch):
    gate = asyncio.Event()
    calls = []
    class Handle:
        async def stream(self):
            def item(kind, **fields):
                return SimpleNamespace(item=SimpleNamespace(model_dump=lambda **kw: {"type":kind, **fields}))
            yield SimpleNamespace(method="item/started",payload=item("fileChange"))
            await gate.wait()
            body = json.dumps(dict(kind="artifact_ready",summary="done",content="draft",question=""))
            yield SimpleNamespace(method="item/completed",payload=item("agentMessage",phase="final_answer",text=body))
            yield SimpleNamespace(method="turn/completed",payload=SimpleNamespace(turn=SimpleNamespace(
                status=SimpleNamespace(value="completed"))))
        async def interrupt(self):
            calls.append("interrupt")
    class Thread:
        id = "durable"
        async def turn(self,*args,**kwargs):
            return Handle()
    class Client:
        def __init__(self,config): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*exc): calls.append("closed")
        async def thread_start(self,**kw): return Thread()
        async def thread_resume(self,key,**kw):
            calls.append(key)
            return Thread()
    monkeypatch.setitem(sys.modules,"openai_codex",SimpleNamespace(AsyncCodex=Client,CodexConfig=SimpleNamespace,
        Sandbox=SimpleNamespace(workspace_write="write"),ApprovalMode=SimpleNamespace(deny_all="deny")))
    async def scenario():
        adapter = create_adapter(AppSettings(backend_adapter="codex"),tmp_path)
        gate.set()
        assert any("文件更新" in event.summary for event in await deliver(adapter))
        gate.clear()
        run = await adapter.submit(brief(2))
        stream = adapter.events(run)
        async for event in stream:
            if "已接单" in event.summary:
                assert await adapter.interrupt(run)
                break
        await stream.aclose()
        assert "durable" in calls and calls[-2:] == ["interrupt","closed"]
        await adapter.close()
    asyncio.run(scenario())


def test_model_and_backend_http(tmp_path, monkeypatch):
    requests = []
    async def handler(req):
        requests.append(req)
        if req.url.path.endswith("models") or req.method=="OPTIONS":
            return httpx.Response(200,json={})
        if req.url.path=="/hook":
            if len([r for r in requests if r.url.path=="/hook" and r.method=="POST"])==1:
                return httpx.Response(200,json={"summary":"sync","content":"同步交付"})
            return httpx.Response(200,headers={"content-type":"text/event-stream"},text=
                'event: progress\ndata: {"summary":"phase"}\n\nevent: artifact_ready\ndata: {"content":"streamed"}\n\n')
        body = json.loads(req.content)
        return httpx.Response(200,json={"choices":[{"message":{"content":"OK" if body["model"]=="front" else "<html>agent</html>"}}]})
    original = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx,"AsyncClient",lambda **kwargs: original(**{**kwargs,"transport":transport}))
    async def scenario():
        store = SettingsStore(tmp_path)
        store.update({"llm_api_key":"front-key","llm_model":"front","llm_base_url":"https://front/v1",
                      "backend_adapter":"openai_compat_agent","backend_model":"agent","backend_api_key":"back-key",
                      "backend_base_url":"https://back/v1"})
        model = FrontModel(store)
        assert (await model.probe())["ok"]
        await model.close()
        agent = create_adapter(store.get(),tmp_path)
        assert (await probe_backend(store.get()))["ok"]
        assert (await deliver(agent))[-1].artifact_content=="<html>agent</html>"
        await deliver(agent,2)
        assert len(json.loads(requests[-1].content)["messages"])==4
        assert requests[0].headers["authorization"]=="Bearer front-key"
        assert requests[-1].headers["authorization"]=="Bearer back-key"
        settings = store.update({"backend_adapter":"http_webhook","backend_webhook_url":"https://back/hook"})
        webhook = create_adapter(settings,tmp_path)
        assert (await probe_backend(settings))["ok"]
        assert (await deliver(webhook))[-1].artifact_content=="同步交付"
        events = await deliver(webhook,2)
        assert events[-1].artifact_content=="streamed" and any(e.summary=="phase" for e in events)
        await webhook.close()
        await agent.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("expired", [False, True])
def test_router_uses_project_and_native_codex(tmp_path, monkeypatch, expired):
    from intent_front.server import create_app
    from intent_front.backends import codex
    project = tmp_path / "project"
    project.mkdir()
    calls = []

    class Thread:
        id = "active-thread"

        async def turn(self, *args, **kwargs):
            return object()

    class Client:
        def __init__(self, config):
            self.cwd = Path(config.cwd)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def thread_resume(self, key, **options):
            assert self.cwd == Path(options["cwd"]) == project
            calls.append(("resume", key))
            if expired:
                raise LookupError("expired")
            return Thread()

        async def thread_start(self, **options):
            calls.append(("start", Path(options["cwd"])))
            return Thread()

    async def final(handle, job):
        (job.cwd / "page.html").write_text("<html>project</html>")
        return ExecutorReply(kind="artifact_ready", summary="done", content="page.html", question="")

    monkeypatch.setattr(codex, "read_turn", final)
    monkeypatch.setitem(sys.modules, "openai_codex", SimpleNamespace(
        AsyncCodex=Client, CodexConfig=SimpleNamespace, Sandbox=SimpleNamespace(workspace_write="write"),
        ApprovalMode=SimpleNamespace(deny_all="deny")))

    async def scenario():
        app = create_app(tmp_path / "data")
        hosts = app.state.hosts
        sid = hosts.report_focus(host_app="codex", workspace_path=str(project), host_session_id="native")["session_id"]
        hosts.store.update({"backend_adapter": "codex"})
        router = app.state.service.adapter
        payload = brief().model_copy(update={"session_id": sid})
        run = await router.submit(payload)
        events = [e async for e in router.events(run)]
        assert events[-1].artifact_content == "<html>project</html>"
        assert calls == ([("resume", "native"), ("start", project)] if expired else [("resume", "native")])
        assert any(("原 Codex 会话不可用" if expired else "已接入原 Codex 会话") in e.summary for e in events)
        archive = Path(events[-1].artifact_ref)
        assert archive.is_relative_to(tmp_path / "data")
        assert (archive.parent.parent / ".codex-thread.json").is_file()
        assert list(project.iterdir()) == [project / "page.html"]
        assert hosts.execution_target(sid, "claude_code")["target_host_session_id"] is None
        hosts.store.update({"backend_reuse_host_session": False})
        run = await router.submit(brief(2).model_copy(update={"session_id": sid}))
        assert [e async for e in router.events(run)][-1].kind == "artifact_ready"
        assert calls[-1][0] == "start" and calls[-1][1].is_relative_to(tmp_path / "data")
        await app.state.service.close()

    asyncio.run(scenario())

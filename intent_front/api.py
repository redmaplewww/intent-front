"""Local authenticated HTTP/SSE interface."""

import asyncio
import json
from typing import Literal
from .host_sessions import HostSessionRegistry
from secrets import compare_digest
from urllib.parse import urlsplit
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse
from .workspace import Workspaces, export_brief
from html import escape
from pydantic import Field

from . import revision
from .backends import probe_backend
from .models import SessionSnapshot
from .lrv_loop import IntentFrontService, ModelError
from .models import StrictModel, WorkScopeProfile
from .scope import draft_scope_from_doc


class BindBody(StrictModel):
    path: str = Field(min_length=1)
    new_session: bool = False


class FocusBody(StrictModel):
    host_app: Literal["antigravity","codex","claude_code","zcode","vscode","terminal","browser","unknown"] = "unknown"
    host_session_id: str | None = None
    workspace_path: str | None = None
    session_title: str = ""
    window_title: str = ""
    process_name: str = ""
    target_title: str = ""
    target_hwnd: int | None = Field(default=None, gt=0)
    source: Literal["heartbeat","watcher","window"] = "heartbeat"


class InjectBody(StrictModel):
    binding_key: str | None = None
    session_id: str | None = None
    text: str = Field(min_length=1, max_length=512 * 1024)


class SessionBody(StrictModel):
    scope_id: str | None = None
    title: str = ""


class DocBody(StrictModel):
    title: str = Field(min_length=1)
    text: str = Field(min_length=1)


class DraftBody(DocBody):
    scope_id: str


class MessageBody(StrictModel):
    client_msg_id: str = Field(min_length=1)
    text: str = Field(min_length=1)


class DispatchBody(StrictModel):
    dispatch_id: str = Field(min_length=1)


class ProposalBody(StrictModel):
    proposal_id: str


class StopBody(StrictModel):
    run_id: str | None = None


def install(app, service, store, token=None):
    async def auth(request: Request):
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "仅允许同源请求")
        if token and not any(compare_digest(token.encode(), request.headers.get(key, "").encode())
                             for key in ("X-Intent-Token", "X-Familiar-Token")):
            raise HTTPException(401, "请输入访问令牌")

    router = APIRouter(prefix="/v1/intent-front", dependencies=[Depends(auth)])

    @router.get("/settings")
    async def settings():
        return store.get().public()

    @router.put("/settings")
    async def update_settings(body: dict):
        try:
            return store.update(body).public()
        except (ValueError, TypeError):
            raise HTTPException(422, "配置字段或类型无效") from None

    @router.post("/settings/test-llm")
    async def test_llm():
        try:
            return await service.llm.probe()
        except Exception:
            return {"ok": False, "detail": "模型连接失败，请检查配置、授权或凭据桥解锁状态。"}

    @router.post("/settings/test-backend")
    async def test_backend():
        return await probe_backend(store.get())

    def require(call, *args):
        try:
            return call(*args)
        except FileNotFoundError:
            raise HTTPException(404, "找不到会话或工作范围") from None
        except ValueError:
            raise HTTPException(
                409, "标识或当前状态不允许此操作，请刷新后重试"
            ) from None

    async def session(sid: str):
        return require(service.session, sid)

    hosts = HostSessionRegistry(store.path.parent, service, store)
    service.host_activity = hosts.activity
    app.state.hosts = hosts

    @router.get("/host/sessions")
    async def host_sessions():
        return hosts.sessions()

    @router.post("/host/focus")
    async def focus(body: FocusBody):
        try:
            return hosts.report_focus(**body.model_dump())
        except (OSError, ValueError):
            raise HTTPException(422, "无法识别唯一的项目会话") from None

    @router.post("/host/sessions/{key:path}/spawn")
    async def spawn(key: str):
        try:
            return hosts.spawn_parallel(service, key)
        except KeyError:
            raise HTTPException(404, "未找到宿主会话") from None

    @router.post("/host/sessions/{key:path}/detach")
    async def detach(key: str):
        try:
            hosts.detach(key)
        except KeyError:
            raise HTTPException(404, "未找到宿主会话") from None
        return {"ok": True}

    @router.get("/host/events")
    async def host_events():
        async def stream():
            queue = asyncio.Queue(maxsize=128)
            hosts.pool_subscribers.add(queue)
            try:
                event, data = "host.sessions", hosts.sessions()
                while True:
                    yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    while True:
                        try:
                            event, data = await asyncio.wait_for(queue.get(), 10)
                            break
                        except asyncio.TimeoutError:
                            yield ": heartbeat\n\n"
            finally:
                hosts.pool_subscribers.discard(queue)
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control":"no-cache"})

    workspaces = Workspaces(store.path.parent)

    @router.get("/workspaces")
    async def list_workspaces():
        return workspaces.all()

    @router.post("/workspaces/bind")
    async def bind_workspace(body: BindBody):
        try:
            return workspaces.bind(service, body.path, body.new_session)
        except (OSError, ValueError, RuntimeError):
            raise HTTPException(422, "目录不存在、无法读取或规则文件无效") from None

    @router.get("/sessions/{sid}/brief/export")
    async def brief_export(s=Depends(session)):
        return export_brief(s)

    @router.post("/desktop/inject")
    async def inject(body: InjectBody, request: Request):
        callback = getattr(app.state, "desktop_inject", None)
        window_token = getattr(app.state, "desktop_window_token", None)
        if window_token and not compare_digest(window_token, request.headers.get("X-Sidecar-Window", "")):
            callback = None
        if body.binding_key is not None or body.session_id is not None:
            target = hosts.target(body.binding_key, body.session_id)
            anchored = getattr(app.state, "desktop_anchor_inject", None)
            if callback and target and anchored:
                pasted = await asyncio.to_thread(anchored, body.text, *target,
                    lambda: hosts.target(body.binding_key, body.session_id) == target)
            else:
                pasted = callback and target and await asyncio.to_thread(callback, body.text, *target)
            if not pasted:
                return {"ok":True, "mode":"clipboard_fallback", "reason":"目标窗口锚点、标题或焦点未通过核验" if callback else "浏览器复制模式"}
        else:
            pasted = callback and await asyncio.to_thread(callback, body.text)
        return {"ok": True, "mode": "pasted" if pasted else "clipboard_fallback"}

    @router.get("/sessions/{sid}/artifacts/{version}/preview")
    async def artifact_preview(version: int, s=Depends(session)):
        item = next((a for a in [s.current_artifact, *reversed(s.historical_artifacts)]
                     if a and a.intent_version == version), None)
        if item is None:
            raise HTTPException(404, "找不到此版本产物")
        content = item.artifact_content or item.summary
        headers = {"Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                   "img-src data:; frame-src 'self' about:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                   "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
        if content.lstrip().lower().startswith(("<html", "<!doctype html")):
            html = ('<!doctype html><meta charset=utf-8><title>产物预览</title>'
                    '<style>body{margin:0}iframe{border:0;width:100vw;height:100vh;display:block}</style>'
                    '<iframe title="产物" sandbox referrerpolicy="no-referrer" srcdoc="' + escape(content) + '"></iframe>')
            return HTMLResponse(html, headers=headers)
        return PlainTextResponse(content, headers=headers)

    @router.get("/scopes")
    async def scopes():
        return service.scopes.all()

    @router.post("/scopes/draft")
    async def draft(body: DraftBody):
        try:
            return await draft_scope_from_doc(
                service.llm, body.scope_id, body.title, body.text
            )
        except ModelError as exc:
            raise HTTPException(503, str(exc)) from None
        except ValueError:
            raise HTTPException(422, "工作范围标识或资料无效") from None

    @router.put("/scopes/{scope_id}")
    async def confirm_scope(scope_id: str, body: WorkScopeProfile):
        if scope_id != body.scope_id:
            raise HTTPException(422, "路径与工作范围标识不一致")
        return service.scopes.confirm_scope(body)

    @router.post("/sessions", status_code=201)
    async def create(body: SessionBody):
        return {
            "session_id": require(service.create, body.scope_id, body.title).session_id
        }

    @router.get("/config")
    async def config():
        return {"canary": True}

    @router.get("/sessions")
    async def history():
        result = []
        for file in sorted(service.directory.glob("*.json"), key=lambda f: f.stat().st_mtime_ns, reverse=True):
            s = service.sessions.get(file.stem) or SessionSnapshot.model_validate_json(file.read_bytes())
            label = s.title or next((m.text[:48] for m in s.messages if m.role == "user"), "")
            result.append({"session_id": s.session_id, "title": label or "新会话"})
        return result

    @router.get("/sessions/{sid}")
    async def snapshot(s=Depends(session)):
        return {**s.model_dump(), **revision.presentation(s, service.turns.get(s.session_id))}

    @router.post("/sessions/{sid}/messages", status_code=202)
    async def receive(body: MessageBody, s=Depends(session)):
        msg = service.receive(s, body.text, body.client_msg_id)
        return {"msg_id": msg.msg_id, "status": "received"}

    @router.post("/sessions/{sid}/docs", status_code=201)
    async def document(body: DocBody, s=Depends(session)):
        return {"doc_id": service.document(s, body.title, body.text)}

    @router.post("/sessions/{sid}/scope-proposal/confirm")
    async def proposal(body: ProposalBody, s=Depends(session)):
        return require(service.confirm_proposal, s, body.proposal_id)

    @router.post("/sessions/{sid}/dispatch/confirm", status_code=202)
    async def confirm_dispatch(body: DispatchBody, s=Depends(session)):
        try:
            return await service.confirm_dispatch(s, body.dispatch_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/sessions/{sid}/dispatch/cancel")
    async def cancel_dispatch(body: DispatchBody, s=Depends(session)):
        return {"cancelled": require(service.cancel_dispatch, s, body.dispatch_id)}

    @router.post("/sessions/{sid}/runs/{run_id}/retry", status_code=202)
    async def retry_backend(run_id: str, s=Depends(session)):
        try:
            return await service.retry_backend(s, run_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @router.post("/sessions/{sid}/stop")
    async def stop(body: StopBody, s=Depends(session)):
        return {"interrupted": await service.stop(s, body.run_id)}

    @router.post("/sessions/{sid}/retry/{msg_id}", status_code=202)
    async def retry(msg_id: str, s=Depends(session)):
        require(service.retry, s, msg_id)
        return {"msg_id": msg_id, "status": "retrying"}

    @router.get("/sessions/{sid}/events")
    async def events(request: Request, after: int = Query(0, ge=0), s=Depends(session)):
        async def stream():
            cursor = after
            queue = asyncio.Queue(maxsize=1)
            listeners = service.subscribers.setdefault(s.session_id, set())
            listeners.add(queue)
            try:
                while True:
                    while cursor < len(s.events):
                        event = s.events[cursor]
                        yield f"id: {event.seq}\nevent: {event.kind}\ndata: {event.model_dump_json()}\n\n"
                        cursor = event.seq
                    try:
                        await asyncio.wait_for(queue.get(), 12)
                    except asyncio.TimeoutError:
                        yield ": heartbeat\n\n"
            finally:
                listeners.discard(queue)
                if not listeners:
                    service.subscribers.pop(s.session_id, None)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    app.include_router(router)
    return service

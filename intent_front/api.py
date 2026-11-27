"""Local authenticated HTTP/SSE interface."""

import asyncio
from secrets import compare_digest
from urllib.parse import urlsplit
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import Field

from . import revision
from .backends import probe_backend
from .models import SessionSnapshot
from .lrv_loop import IntentFrontService, ModelError
from .models import StrictModel, WorkScopeProfile
from .scope import draft_scope_from_doc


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

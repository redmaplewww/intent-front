"""System-level E2E verification for the async collaboration architecture (REQ-01..REQ-07).

All services bind to loopback on random free ports and use ``tmp_path`` for state.
No personal paths, credentials or external network access are involved.
"""
from __future__ import annotations

import asyncio
import json
import socket
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn

from intent_front.backends.base import RunRef
from intent_front.llm import ModelError
from intent_front.models import BackendEvent
from intent_front.server import create_app

API = "/v1/intent-front"


class FakeLLM:
    """Scripted LRV model double that records every context it receives."""

    def __init__(self, script):
        self.script = script
        self.calls = []
        self.contexts = []
        self.closed = False

    async def infer(self, stage, context, schema):
        self.calls.append((stage, context))
        if stage == "lrv_step":
            self.contexts.append(context)
        result = self.script(stage, context)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    async def close(self):
        self.closed = True


def step(**overrides):
    data = {
        "thought_summary": "ok",
        "ledger_patch": {},
        "feynman_restate": "ok",
        "next_action": "reply_human_only",
        "backend_impact": "none",
    }
    data.update(overrides)
    return data


def message_text(context):
    pending = context.get("pending_user_messages") or []
    return "\n".join(item["text"] for item in pending) or context["trigger"].get("text", "")


class ControlledJob:
    """One backend run whose progress, decision and artifact are released by the test."""

    def __init__(self, run, progress=(), artifact="ARTIFACT", question=None):
        self.run = run
        self.progress = list(progress)
        self.artifact_text = artifact
        self.question = question
        self.release = asyncio.Event()
        self.decision = None
        self.cancelled = False
        self.ignore_interrupt = False
        self.interrupted = False

    async def stream(self):
        for summary in self.progress:
            yield BackendEvent(
                run_id=self.run.run_id,
                intent_version=self.run.intent_version,
                kind="progress",
                summary=summary,
            )
        if self.question is not None:
            self.decision = asyncio.get_running_loop().create_future()
            yield BackendEvent(
                run_id=self.run.run_id,
                intent_version=self.run.intent_version,
                kind="need_decision",
                question=self.question,
                context="等待用户裁决",
            )
            answer = await self.decision
            if answer is None:
                return
        else:
            await self.release.wait()
        if self.cancelled and not self.ignore_interrupt:
            return
        yield BackendEvent(
            run_id=self.run.run_id,
            intent_version=self.run.intent_version,
            kind="artifact_ready",
            summary="完成",
            artifact_content=self.artifact_text.format(version=self.run.intent_version),
        )


class ControlledAdapter:
    """Backend double with explicit per-run control; acts as AdapterRouter-compatible."""

    def __init__(self, progress=(), artifact="v{version}", question=None):
        self.default_progress = tuple(progress)
        self.default_artifact = artifact
        self.default_question = question
        self.jobs = {}
        self.interrupts = []
        self.reply_calls = []
        self.submit_count = 0
        self.closed = False

    async def submit(self, brief):
        self.submit_count += 1
        run = RunRef(run_id=f"run-{self.submit_count}", intent_version=brief.intent_version)
        self.jobs[run.run_id] = ControlledJob(
            run, self.default_progress, self.default_artifact, self.default_question
        )
        return run

    async def events(self, run):
        job = self.jobs[run.run_id]
        async for event in job.stream():
            yield event

    async def interrupt(self, run):
        job = self.jobs.get(run.run_id)
        if not job:
            return False
        self.interrupts.append(run.run_id)
        job.interrupted = True
        if job.ignore_interrupt:
            return True
        job.cancelled = True
        if job.decision is not None and not job.decision.done():
            job.decision.set_result(None)
        job.release.set()
        return True

    async def reply_decision(self, run, answer):
        job = self.jobs.get(run.run_id)
        if not job or job.decision is None or job.decision.done():
            return False
        self.reply_calls.append((run.run_id, answer))
        job.decision.set_result(answer)
        return True

    async def close(self):
        self.closed = True
        for job in self.jobs.values():
            job.release.set()


class SSEReader:
    """Background parser for real HTTP SSE frames."""

    def __init__(self, response):
        self.response = response
        self.frames = []
        self._changed = asyncio.Event()
        self._task = asyncio.create_task(self._pump())

    async def _pump(self):
        frame = {}
        try:
            async for line in self.response.aiter_lines():
                if line.startswith(":"):
                    continue
                if not line:
                    if frame:
                        self.frames.append(frame)
                        self._changed.set()
                        frame = {}
                    continue
                key, _, value = line.partition(": ")
                if key == "id":
                    frame["id"] = int(value)
                elif key == "event":
                    frame["event"] = value
                elif key == "data":
                    frame["data"] = json.loads(value)
        except (asyncio.CancelledError, httpx.HTTPError):
            pass

    async def until(self, predicate, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self.frames):
                return self.frames
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), min(0.25, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                pass
        raise AssertionError(f"SSE timeout; frames={[f['event'] for f in self.frames]}")

    async def close(self):
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        await self.response.aclose()


@asynccontextmanager
async def serve(app):
    """Run a real uvicorn server on a random loopback port and yield an HTTP client."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=1))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if task.done():
                await task
            await asyncio.sleep(0.01)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}{API}", timeout=15, trust_env=False
        ) as client:
            yield client
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


async def open_sse(stack, client, path):
    response = await stack.enter_async_context(client.stream("GET", path))
    assert response.status_code == 200, await response.aread()
    return SSEReader(response)


async def snapshot(client, sid):
    response = await client.get(f"sessions/{sid}")
    assert response.status_code == 200, response.text
    return response.json()


async def wait_snapshot(client, sid, predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = await snapshot(client, sid)
        if predicate(snap):
            return snap
        await asyncio.sleep(0.03)
    raise AssertionError(f"snapshot condition timeout: {snap}")


def app_with(tmp_path, llm, adapter, **settings):
    app = create_app(tmp_path)
    service = app.state.service
    service.llm = llm
    service.adapter = adapter
    service.store.update({"dispatch_policy": "auto", **settings})
    return app


def test_fast_ack_and_inflight_progress_no_interrupt(tmp_path):
    async def scenario():
        def script(stage, context):
            text = message_text(context)
            if "做到哪一步" in text:
                return step(feynman_restate="目前正在生成处置台", backend_impact="none")
            return step(ledger_patch={"goal": "生成 HTML 处置台"}, next_action="dispatch_execute",
                        backend_impact="supersede", feynman_restate="已派发")

        llm = FakeLLM(script)
        adapter = ControlledAdapter(
            progress=("正在扫描目录", "正在生成 HTML 处置台"), artifact="<html>V1</html>"
        )
        async with serve(app_with(tmp_path, llm, adapter)) as client:
            sid = (await client.post("sessions", json={"title": "fast-ack"})).json()["session_id"]
            assert (await client.post(f"sessions/{sid}/messages",
                                      json={"client_msg_id": "start", "text": "开始执行"})).status_code == 202
            await wait_snapshot(client, sid, lambda s: sum(
                e["kind"] == "backend.progress" for e in s["events"]) >= 2)
            started = time.perf_counter()
            response = await client.post(f"sessions/{sid}/messages",
                                         json={"client_msg_id": "progress", "text": "做到哪一步了？"})
            elapsed = time.perf_counter() - started
            assert response.status_code == 202
            assert elapsed < 0.5, f"fast ack took {elapsed:.3f}s"
            snap = await wait_snapshot(client, sid, lambda s: any(
                m["text"] == "做到哪一步了？" and m["status"] == "replied" for m in s["messages"]))
            assert any(
                "正在生成 HTML 处置台" in json.dumps(ctx["progress"], ensure_ascii=False)
                for ctx in llm.contexts), "LRV never saw the latest backend progress"
            assert adapter.interrupts == []
            adapter.jobs["run-1"].release.set()
            snap = await wait_snapshot(client, sid, lambda s: s["current_artifact"] is not None)
            assert snap["current_artifact"]["artifact_content"] == "<html>V1</html>"
            assert snap["runs"][-1]["status"] == "completed"

    asyncio.run(scenario())


def test_supersede_version_fence_and_late_v1_artifact(tmp_path):
    async def scenario():
        def script(stage, context):
            return step(ledger_patch={"goal": "生成最终稿"}, next_action="dispatch_execute",
                        backend_impact="supersede", feynman_restate="按改口派发")

        llm = FakeLLM(script)
        adapter = ControlledAdapter()
        app = app_with(tmp_path, llm, adapter)
        async with serve(app) as client:
            for late_first in (False, True):
                sid = (await client.post("sessions", json={"title": f"supersede-{late_first}"})).json()["session_id"]
                await client.post(f"sessions/{sid}/messages", json={"client_msg_id": "v1", "text": "先出一版"})
                await wait_snapshot(client, sid, lambda s: len(s["runs"]) == 1)
                v1_job = adapter.jobs[f"run-{adapter.submit_count}"]
                v1_job.ignore_interrupt = True
                await client.post(f"sessions/{sid}/messages",
                                  json={"client_msg_id": "v2", "text": "改成最终版 V2"})
                snap = await wait_snapshot(client, sid, lambda s: len(s["runs"]) == 2)
                v2_job = adapter.jobs[f"run-{adapter.submit_count}"]
                assert snap["briefs"][-1]["supersedes_version"] == 1
                if late_first:
                    v1_job.artifact_text = "V1_EARLY_STALE"
                    v1_job.release.set()
                    await wait_snapshot(client, sid, lambda s: any(
                        h["intent_version"] == 1 for h in s["historical_artifacts"]))
                    v2_job.artifact_text = "V2_FINAL"
                else:
                    v2_job.artifact_text = "V2_OK"
                    v2_job.release.set()
                    await wait_snapshot(client, sid, lambda s: s["current_artifact"] is not None
                                        and s["current_artifact"]["intent_version"] == 2)
                    v1_job.artifact_text = "V1_STALE"
                    v1_job.release.set()
                if late_first:
                    v2_job.release.set()
                snap = await wait_snapshot(client, sid, lambda s: s["current_artifact"] is not None
                                           and s["runs"][-1]["status"] == "completed")
                assert snap["current_artifact"]["intent_version"] == 2
                assert snap["current_artifact"]["artifact_content"] == ("V2_FINAL" if late_first else "V2_OK")
                assert [h["intent_version"] for h in snap["historical_artifacts"]] == [1]
                assert snap["historical_artifacts"][0]["artifact_content"] == (
                    "V1_EARLY_STALE" if late_first else "V1_STALE")
                notices = [e["data"].get("notice", "") for e in snap["events"]
                           if e["kind"] == "artifact.historical"]
                assert any("已归档为历史" in notice for notice in notices)

    asyncio.run(scenario())


def test_dispatch_policy_gate_and_stale_confirm_409(tmp_path):
    async def scenario():
        def script(stage, context):
            text = message_text(context)
            if "讨论" in text:
                return step(feynman_restate="先讨论边界，不派工")
            action = "dispatch_execute" if any(
                key in text for key in ("执行", "改掉", "按方案")) else "dispatch_draft"
            return step(ledger_patch={"goal": "导航瘦身"},
                        next_action=action, backend_impact="supersede",
                        feynman_restate="执行简报待确认" if action == "dispatch_execute" else "草稿待确认")

        llm = FakeLLM(script)
        adapter = ControlledAdapter()
        app = app_with(tmp_path, llm, adapter, dispatch_policy="confirm_execute")
        async with serve(app) as client:
            sid = (await client.post("sessions", json={"title": "gate"})).json()["session_id"]
            async with AsyncExitStack() as stack:
                sse = await open_sse(stack, client, f"sessions/{sid}/events")
                await client.post(f"sessions/{sid}/messages",
                                  json={"client_msg_id": "g1", "text": "这批一起改掉"})
                snap = await wait_snapshot(client, sid, lambda s: s["pending_dispatch"] is not None)
                dispatch_id = snap["pending_dispatch"]["dispatch_id"]
                assert snap["pending_dispatch"]["mode"] == "execute"
                assert snap["runs"] == []
                await sse.until(lambda frames: any(
                    frame["event"] == "dispatch.pending" and
                    frame["data"]["data"]["dispatch_id"] == dispatch_id for frame in frames))
                exported = (await client.get(f"sessions/{sid}/brief/export")).json()
                assert exported["source"] == "pending_brief"
                assert "导航瘦身" in exported["markdown"]

                await client.post(f"sessions/{sid}/messages",
                                  json={"client_msg_id": "g2", "text": "先讨论一下边界"})
                snap = await wait_snapshot(client, sid, lambda s: s["pending_dispatch"] is None)
                assert any(e["kind"] == "dispatch.cleared" for e in snap["events"])
                stale = await client.post(f"sessions/{sid}/dispatch/confirm",
                                          json={"dispatch_id": dispatch_id})
                assert stale.status_code == 409, stale.text
                assert (await snapshot(client, sid))["runs"] == []

                await client.post(f"sessions/{sid}/messages",
                                  json={"client_msg_id": "g3", "text": "确认按方案执行"})
                snap = await wait_snapshot(client, sid, lambda s: s["pending_dispatch"] is not None)
                fresh_id = snap["pending_dispatch"]["dispatch_id"]
                assert fresh_id != dispatch_id
                confirmed = await client.post(f"sessions/{sid}/dispatch/confirm",
                                              json={"dispatch_id": fresh_id})
                assert confirmed.status_code == 202, confirmed.text
                snap = await wait_snapshot(client, sid, lambda s: len(s["runs"]) == 1)
                assert snap["pending_dispatch"] is None

            # cancel must clear pending dispatch and emit dispatch.cancelled
            await client.post(f"sessions/{sid}/messages",
                              json={"client_msg_id": "g4", "text": "这批一起改掉"})
            snap = await wait_snapshot(client, sid, lambda s: s["pending_dispatch"] is not None)
            cancel_id = snap["pending_dispatch"]["dispatch_id"]
            cancelled = await client.post(f"sessions/{sid}/dispatch/cancel",
                                          json={"dispatch_id": cancel_id})
            assert cancelled.status_code == 200 and cancelled.json()["cancelled"] is True
            snap = await wait_snapshot(client, sid, lambda s: s["pending_dispatch"] is None)
            assert any(e["kind"] == "dispatch.cancelled" for e in snap["events"])
            assert len(snap["runs"]) == 1

            assert (await client.put("settings", json={"dispatch_policy": "align_only"})).status_code == 200
            sid2 = (await client.post("sessions", json={"title": "align"})).json()["session_id"]
            await client.post(f"sessions/{sid2}/messages",
                              json={"client_msg_id": "a1", "text": "帮我起草交接单"})
            snap2 = await wait_snapshot(client, sid2, lambda s: s["pending_dispatch"] is not None)
            assert snap2["pending_dispatch"]["mode"] == "draft"
            assert snap2["runs"] == []

            assert (await client.put("settings", json={"dispatch_policy": "auto"})).status_code == 200
            sid3 = (await client.post("sessions", json={"title": "auto"})).json()["session_id"]
            await client.post(f"sessions/{sid3}/messages",
                              json={"client_msg_id": "u1", "text": "直接执行吧"})
            snap3 = await wait_snapshot(client, sid3, lambda s: len(s["runs"]) == 1)
            assert snap3["pending_dispatch"] is None

    asyncio.run(scenario())


def test_need_decision_resume_and_fallback_redispatch(tmp_path):
    class DecisionAdapter(ControlledAdapter):
        def __init__(self, resume):
            super().__init__(question="请选择 A 方案还是 B 方案")
            self.resume = resume

        async def submit(self, brief):
            run = await super().submit(brief)
            job = self.jobs[run.run_id]
            if len(self.jobs) == 1:
                job.question = "请选择 A 方案还是 B 方案"
                job.artifact_text = "V1_OK"
            else:
                job.question = None
                job.artifact_text = "V2_OK"
                job.release.set()
            return run

        async def reply_decision(self, run, answer):
            self.reply_calls.append((run.run_id, answer))
            if not self.resume:
                return False
            self.jobs[run.run_id].decision.set_result(answer)
            return True

    async def run_path(resume):
        def script(stage, context):
            if context["trigger"]["role"] == "system":
                return step(next_action="reply_backend_decision",
                            decision_answer="按 A 方案执行", feynman_restate="已回复后端决策")
            return step(ledger_patch={"goal": "需要裁决的任务"}, next_action="dispatch_execute",
                        backend_impact="supersede", feynman_restate="已派发任务")

        llm = FakeLLM(script)
        adapter = DecisionAdapter(resume)
        app = app_with(tmp_path / ("resume" if resume else "fallback"), llm, adapter)
        async with serve(app) as client:
            sid = (await client.post("sessions", json={"title": "decision"})).json()["session_id"]
            await client.post(f"sessions/{sid}/messages",
                              json={"client_msg_id": "d1", "text": "开始处理，遇阻就问我"})
            if resume:
                snap = await wait_snapshot(client, sid, lambda s: any(
                    e["kind"] == "backend.resumed" for e in s["events"]))
                assert len(snap["runs"]) == 1
                assert adapter.reply_calls == [("run-1", "按 A 方案执行")]
                snap = await wait_snapshot(client, sid, lambda s: s["current_artifact"] is not None)
                assert snap["current_artifact"]["intent_version"] == 1
                assert snap["current_artifact"]["artifact_content"] == "V1_OK"
                assert any(m["role"] == "system" and "请选择" in m["text"] for m in snap["messages"])
            else:
                snap = await wait_snapshot(client, sid, lambda s: len(s["runs"]) == 2 and
                                           s["current_artifact"] is not None)
                assert snap["runs"][0]["status"] == "interrupted"
                assert snap["briefs"][-1]["supersedes_version"] == 1
                assert snap["current_artifact"]["intent_version"] == 2
                assert snap["current_artifact"]["artifact_content"] == "V2_OK"
                assert "按 A 方案执行" in [item["text"] for item in snap["ledger"]["confirmed"]]

    async def scenario():
        await run_path(True)
        await run_path(False)

    asyncio.run(scenario())


def test_multi_project_concurrent_sse_and_anchored_inject(tmp_path):
    async def scenario():
        parent = tmp_path / "projects"
        alpha, beta = parent / "ProjAlpha", parent / "ProjBeta"
        for path, rules in ((alpha, "Alpha 项目规则"), (beta, "Beta 项目规则")):
            path.mkdir(parents=True)
            (path / "AGENTS.md").write_text(rules, encoding="utf8")

        def script(stage, context):
            text = message_text(context)
            if context["previous_brief"] is None:
                return step(ledger_patch={"goal": text[:200]}, next_action="dispatch_draft",
                            backend_impact="supersede", feynman_restate="已派发草稿：" + text)
            return step(feynman_restate="已记录：" + text)

        app = create_app(tmp_path / "state")
        app.state.service.llm = FakeLLM(script)
        app.state.service.store.update({"project_roots": [str(parent)], "dispatch_policy": "auto",
                                        "backend_adapter": "mock", "backend_reuse_host_session": True})
        titles = {101: "ProjAlpha - Antigravity", 102: "ProjAlpha - Antigravity",
                  201: "ProjBeta - Antigravity"}
        pasted = []

        def inject(text, hwnd, name):
            if name in titles.get(hwnd, ""):
                pasted.append(hwnd)
                return True
            return False

        app.state.desktop_inject = inject
        async with serve(app) as client:
            focuses = []
            for path, hwnd, title in ((alpha, 101, "Alpha-1"), (alpha, 102, "Alpha-2"),
                                      (beta, 201, "Beta-1")):
                response = await client.post("host/focus", json={
                    "host_app": "antigravity", "workspace_path": str(path),
                    "session_title": title, "window_title": f"{path.name} - Antigravity",
                    "target_hwnd": hwnd, "source": "window"})
                assert response.status_code == 200, response.text
                focuses.append(response.json())
            ids = [item["session_id"] for item in focuses]
            keys = [item["binding"]["binding_key"] for item in focuses]
            assert len(set(ids)) == 3 and len(set(keys)) == 3
            async with AsyncExitStack() as stack:
                left = await open_sse(stack, client, f"sessions/{ids[0]}/events")
                right = await open_sse(stack, client, f"sessions/{ids[0]}/events")
                pool = await open_sse(stack, client, "host/events")

                async def send_round(round_name):
                    return await asyncio.gather(*(
                        client.post(f"sessions/{sid}/messages", json={
                            "client_msg_id": f"{label}-{round_name}",
                            "text": f"{label} {round_name}"})
                        for label, sid in zip(("Alpha-1", "Alpha-2", "Beta-1"), ids)))

                assert all(r.status_code == 202 for r in await send_round("r1"))
                for sid in ids:
                    await wait_snapshot(client, sid, lambda s: any(
                        m["role"] == "user" and m["status"] == "replied" for m in s["messages"]))
                    await wait_snapshot(client, sid, lambda s: s["current_artifact"] is not None)
                assert all(r.status_code == 202 for r in await send_round("r2"))
                for sid in ids:
                    await wait_snapshot(client, sid, lambda s: sum(
                        m["role"] == "user" and m["status"] == "replied" for m in s["messages"]) >= 2)
                await left.until(lambda frames: sum(
                    frame["event"] == "message.replied" for frame in frames) >= 2, timeout=15)
                await right.until(lambda frames: sum(
                    frame["event"] == "message.replied" for frame in frames) >= 2, timeout=15)
                await pool.until(lambda frames: all(any(
                    frame["event"] == "session.replied" and frame["data"].get("session_id") == sid
                    for frame in frames) for sid in ids), timeout=15)

                def triples(frames):
                    return [(f["id"], f["event"], f["data"]) for f in frames]

                assert triples(left.frames) == triples(right.frames)
                frames = list(left.frames)
                split = frames[len(frames) // 2]["id"]
                await left.close()
                replay = await open_sse(stack, client, f"sessions/{ids[0]}/events?after={split}")
                suffix = [f for f in frames if f["id"] > split]
                await replay.until(lambda got: len(got) >= len(suffix), timeout=10)
                assert triples(replay.frames[:len(suffix)]) == triples(suffix)

                for index, sid in enumerate(ids):
                    snap = await snapshot(client, sid)
                    labels = ("Alpha-1", "Alpha-2", "Beta-1")
                    own, other = labels[index], [x for x in labels if x != labels[index]]
                    for message in (m for m in snap["messages"] if m["role"] == "user"):
                        assert own in message["text"]
                        assert not any(name in message["text"] for name in other)
                    assert snap["docs"][0]["text"] == ("Alpha 项目规则" if index < 2 else "Beta 项目规则")
                    assert own in snap["ledger"]["goal"]
                    ref = snap["current_artifact"]["artifact_ref"]
                    assert Path(ref).is_relative_to(tmp_path / "state")
                    assert sid in Path(ref).parts
                alpha_refs = [Path((await snapshot(client, sid))["current_artifact"]["artifact_ref"])
                              for sid in ids[:2]]
                assert alpha_refs[0].parent.parent != alpha_refs[1].parent.parent
                assert (await snapshot(client, ids[0]))["docs"][0]["text"] == \
                    (await snapshot(client, ids[1]))["docs"][0]["text"]

                injected = await client.post("desktop/inject", json={
                    "binding_key": keys[0], "session_id": ids[0], "text": "补一句"})
                assert injected.json()["mode"] == "pasted"
                titles[101] = "ProjBeta - Antigravity"
                blocked = await client.post("desktop/inject", json={
                    "binding_key": keys[0], "session_id": ids[0], "text": "补一句"})
                assert blocked.json()["mode"] == "clipboard_fallback"
                assert pasted == [101]

    asyncio.run(scenario())


def test_burst_coalesce_failed_batch_and_hard_stop(tmp_path):
    async def scenario():
        seen = []
        fail = {"on": True}
        slow = {"on": False}

        async def script(stage, context):
            text = message_text(context)
            batch = [m["text"] for m in context.get("pending_user_messages", [])]
            seen.append(batch)
            if "b2" in text and fail["on"]:
                raise ModelError("batch boom", retryable=False)
            if slow["on"] and "慢思考" in text:
                await asyncio.sleep(10)
            if batch and batch[-1] in {"m1", "m2", "b1"}:
                await asyncio.sleep(0.4)
            if "执行慢任务" in text:
                return step(ledger_patch={"goal": "慢任务"}, next_action="dispatch_execute",
                            backend_impact="supersede", feynman_restate="已派发慢任务")
            return step(feynman_restate="ok:" + "+".join(batch))

        llm = FakeLLM(script)
        adapter = ControlledAdapter()
        async with serve(app_with(tmp_path, llm, adapter, dispatch_policy="auto")) as client:
            sid = (await client.post("sessions", json={"title": "burst"})).json()["session_id"]
            for text in ("m1", "m2", "m3"):
                await client.post(f"sessions/{sid}/messages",
                                  json={"client_msg_id": text, "text": text})
                await asyncio.sleep(0.03)
            snap = await wait_snapshot(client, sid, lambda s: len(s["messages"]) >= 4 and all(
                m["status"] == "replied" for m in s["messages"] if m["role"] == "user"))
            assert [m["status"] for m in snap["messages"] if m["role"] == "user"] == ["replied"] * 3
            assert ["m1", "m2", "m3"] in seen

            replies = {}
            for text in ("b1", "b2"):
                response = await client.post(f"sessions/{sid}/messages",
                                             json={"client_msg_id": text, "text": text})
                replies[text] = response.json()["msg_id"]
                await asyncio.sleep(0.03)
            snap = await wait_snapshot(client, sid, lambda s: any(
                m["msg_id"] == replies["b2"] and m["status"] == "failed" for m in s["messages"]))
            b1 = next(m for m in snap["messages"] if m["msg_id"] == replies["b1"])
            b2 = next(m for m in snap["messages"] if m["msg_id"] == replies["b2"])
            assert b2["status"] == "failed"
            assert b1["status"] == "failed" and b1["error"].startswith("与下条合并失败：")
            await client.post(f"sessions/{sid}/messages",
                              json={"client_msg_id": "next", "text": "m_next"})
            snap = await wait_snapshot(client, sid, lambda s: any(
                m["text"] == "m_next" and m["status"] == "replied" for m in s["messages"]))
            assert next(m for m in snap["messages"] if m["msg_id"] == replies["b1"])["status"] == "failed"
            assert next(m for m in snap["messages"] if m["msg_id"] == replies["b2"])["status"] == "failed"

            fail["on"] = False
            retried = await client.post(f"sessions/{sid}/retry/{replies['b2']}")
            assert retried.status_code == 202, retried.text
            snap = await wait_snapshot(client, sid, lambda s: all(
                next(m for m in s["messages"] if m["msg_id"] == replies[key])["status"] == "replied"
                for key in ("b1", "b2")))
            assert seen[-1] == ["b1", "b2"]

            slow["on"] = True
            await client.post(f"sessions/{sid}/messages",
                              json={"client_msg_id": "slow-run", "text": "执行慢任务"})
            await wait_snapshot(client, sid, lambda s: len(s["runs"]) == 1)
            await client.post(f"sessions/{sid}/messages",
                              json={"client_msg_id": "slow-think", "text": "慢思考"})
            await wait_snapshot(client, sid, lambda s: any(
                m["text"] == "慢思考" and m["status"] == "received" for m in s["messages"]))
            stopped = await client.post(f"sessions/{sid}/stop", json={})
            assert stopped.status_code == 200 and stopped.json()["interrupted"] is True
            snap = await wait_snapshot(client, sid, lambda s: s["runs"][-1]["status"] == "interrupted")
            assert next(m for m in snap["messages"] if m["text"] == "慢思考")["status"] == "interrupted"

    asyncio.run(scenario())


def test_large_docs_excerpt_budget_and_clean_project_dir_binding(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from intent_front.backends import codex, create_adapter
    from intent_front.backends.base import ExecutorReply
    from intent_front.backends.claude_code import ClaudeAdapter
    from intent_front.backends.mock import MockBackendAdapter
    from intent_front.config import AppSettings, SettingsStore
    from intent_front.lrv_loop import IntentFrontService
    from intent_front.models import IntentBrief

    def make_doc(title, heading, body, marker):
        parts = [f"# {title} · 总览\n本文件是 {marker} 的完整规范。"]
        for index in range(1, 26):
            parts.append(f"## 第 {index} 节 · 常规模块\n" + ("背景填充内容，用于模拟超长技术文档。" * 40))
        parts.append(f"## {heading}\n{body}\n" + (f"细节补充（{marker}）：" * 80))
        return "\n".join(parts)

    text_a = make_doc("记忆规范", "G02 记忆双写冲突",
                      "MapleMeM 与内置 memory_compiler 同时写入 .agents 导致覆盖，必须收口为单一真相源。",
                      "DOC-ALPHA")
    text_b = make_doc("搜索规范", "G03 四套搜索并存",
                      "关键词、向量、图谱、目录四套搜索并存，需统一召回并保留 #/recall 点击闭环。",
                      "DOC-BETA")
    assert len(text_a.encode("utf8")) > 20 * 1024 and len(text_b.encode("utf8")) > 20 * 1024

    doc_a_id = ""

    def doc_script(stage, context):
        return step(next_action="read_more_doc", requested_doc_id=doc_a_id,
                    feynman_restate="继续读取授权资料")

    llm = FakeLLM(doc_script)
    store = SettingsStore(tmp_path)
    service = IntentFrontService(tmp_path, llm, MockBackendAdapter(store.get(), tmp_path), store=store)

    async def doc_scenario():
        nonlocal doc_a_id
        try:
            session = service.create(title="large-docs")
            doc_a_id = service.document(session, "记忆规范.md", text_a)
            service.document(session, "搜索规范.md", text_b)
            service.receive(session, "G02 记忆双写冲突怎么收口？", "doc-q")
            await asyncio.gather(*list(service.workers), return_exceptions=True)
        finally:
            await service.close()

    asyncio.run(doc_scenario())
    first = llm.contexts[0]
    assert len(first["documents"]) == 2
    for outline in first["documents"]:
        assert outline["sections"] and len(outline["sections"]) <= 12
        assert outline["chars"] == len(text_a if "记忆" in outline["title"] else text_b)
    matched = first["matched_doc_excerpts"]
    assert sum(len(item["excerpt"]) for item in matched) <= 4300
    assert any("MapleMeM" in item["excerpt"] and "G02" in item["excerpt"] for item in matched)
    reads = [item for context in llm.contexts for item in context["observations"]
             if item.startswith("[已读资料")]
    assert max(sum(item.startswith("[已读资料") for item in context["observations"])
               for context in llm.contexts) == 1, "the same document must not be read twice"
    excerpt = reads[0].split("\n", 1)[1]
    assert len(excerpt) <= 4200
    assert len(excerpt) < len(text_a)
    assert any("没有更多可读资料" in item for context in llm.contexts
               for item in context["observations"])

    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text("项目规则", encoding="utf8")
    data_root = tmp_path / "data"
    app = create_app(data_root)
    hosts = app.state.hosts
    sid = hosts.report_focus(host_app="codex", workspace_path=str(project),
                             host_session_id="native")["session_id"]
    hosts.store.update({"backend_adapter": "codex", "backend_reuse_host_session": True})
    calls = []

    class Thread:
        id = "thread-x"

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
            calls.append(("resume", Path(options["cwd"])))
            raise LookupError("expired")

        async def thread_start(self, **options):
            calls.append(("start", Path(options["cwd"])))
            return Thread()

    async def final(handle, job):
        (job.cwd / "deliverable.html").write_text("<html>ok</html>", encoding="utf8")
        return ExecutorReply(kind="artifact_ready", summary="done",
                             content="deliverable.html", question="")

    monkeypatch.setattr(codex, "read_turn", final)
    monkeypatch.setitem(sys.modules, "openai_codex", SimpleNamespace(
        AsyncCodex=Client, CodexConfig=SimpleNamespace, Sandbox=SimpleNamespace(workspace_write="write"),
        ApprovalMode=SimpleNamespace(deny_all="deny")))

    async def binding_scenario():
        router = app.state.service.adapter
        brief = IntentBrief(session_id=sid, intent_version=1, mode="execute", goal="交付页面")
        run = await router.submit(brief)
        events = [event async for event in router.events(run)]
        assert calls == [("resume", project), ("start", project)]
        assert any("原 Codex 会话不可用" in event.summary for event in events)
        assert events[-1].kind == "artifact_ready"
        archive = Path(events[-1].artifact_ref)
        assert archive.is_relative_to(data_root)
        assert (archive.parent.parent / ".codex-thread.json").is_file()
        assert not (project / ".codex-thread.json").exists()
        assert not (project / ".familiar-artifacts").exists()
        assert sorted(path.name for path in project.iterdir()) == ["AGENTS.md", "deliverable.html"]

        claude_calls = []

        async def fake_lines(self, job, args, prompt):
            claude_calls.append((list(args), job.cwd, job.directory))
            (job.cwd / "claude.html").write_text("<html>claude</html>", encoding="utf8")
            yield json.dumps({"type": "system", "subtype": "init", "session_id": "persistent"})
            yield json.dumps({"type": "result", "result": "claude.html"})

        monkeypatch.setattr(ClaudeAdapter, "lines", fake_lines)
        claude = create_adapter(AppSettings(backend_adapter="claude_code"), data_root)
        try:
            run2 = await claude.submit(brief.model_copy(update={"intent_version": 2}),
                                       target_workspace=project, target_host_session_id="external")
            job = claude.jobs[run2.run_id]
            assert job.cwd == project
            claude_events = [event async for event in claude.events(run2)]
            assert claude_events[-1].kind == "artifact_ready"
            assert (job.directory / ".claude-session.json").is_file()
            assert claude_calls[-1][0][-2:] == ["--resume", "external"]
            assert not (project / ".claude-session.json").exists()
            assert not any(path.name.startswith(".") for path in project.iterdir())
        finally:
            await claude.close()
            await app.state.service.close()

    asyncio.run(binding_scenario())


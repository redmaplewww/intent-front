import asyncio
import json
from pathlib import Path

import httpx
from pydantic import ValidationError

from . import revision
from .doc_index import doc_outline, extract_relevant_excerpt, preselect_excerpts
from .ledger import apply_patch, new_id
from .models import (CaseVerifyOutput, Document, FrontEvent, LedgerPatch, LRVStepOutput,
                     Message, PendingDispatch, PendingProposal, SessionSnapshot)
from .scope import ScopeStore, atomic_json, checked_id
from .backends.base import compile_brief, receive_artifact
from .llm import ModelError

MAX_INNER_LOOPS = 3

async def call_llm_with_retry(llm, stage, context, schema, validate=None):
    for attempt in range(2):
        try:
            raw = await llm.infer(stage, context, schema)
            result = schema.model_validate(
                json.loads(raw) if isinstance(raw, (bytes, str)) else raw
            )
            if validate:
                validate(result)
            return result
        except (
            TimeoutError,
            asyncio.TimeoutError,
            httpx.TimeoutException,
            httpx.RequestError,
            json.JSONDecodeError,
            ValueError,
            httpx.HTTPStatusError,
            ModelError,
        ) as exc:
            if isinstance(exc, ModelError) and not exc.retryable:
                raise
            if isinstance(
                exc, httpx.HTTPStatusError
            ) and exc.response.status_code not in (429, 502, 503, 504):
                raise
            if attempt:
                raise ModelError(
                    f"{stage} 未成功（{str(exc) if isinstance(exc, ModelError) else type(exc).__name__}），可重试。"
                ) from None
            if isinstance(
                exc,
                (
                    TimeoutError,
                    asyncio.TimeoutError,
                    httpx.TimeoutException,
                    httpx.RequestError,
                    httpx.HTTPStatusError,
                    ModelError,
                ),
            ):
                await asyncio.sleep(1.0)
            hint = "请修正格式、字段类型和长度，返回完整有效的 JSON。"
            if isinstance(exc, ValidationError):
                hint += " ".join(f"{e['loc']} {e['msg']}" for e in exc.errors()[:4])
            elif isinstance(exc, ValueError) and not isinstance(
                exc, json.JSONDecodeError
            ):
                hint += str(exc)
            context = {**context, "repair": hint}


def discussion_only(text):
    return any(term in text for term in ("先讨论", "先聊聊", "别动手", "不要做页面"))


class IntentFrontService:
    def __init__(self, data_root, llm, adapter, store=None):
        self.directory = Path(data_root) / "intent_front" / "sessions"
        self.scopes = ScopeStore(data_root)
        self.llm = llm
        self.adapter = adapter
        self.store = store
        self.sessions = {}
        self.turns = {}
        self.workers = set()
        self.locks = {}
        self.subscribers = {}
        self.host_activity = None

    def save(self, s):
        atomic_json(self.directory / (s.session_id + ".json"), s.model_dump())

    def event(self, s, kind, **data):
        s.events.append(FrontEvent(seq=len(s.events) + 1, kind=kind, data=data))
        self.save(s)
        if self.host_activity:
            self.host_activity(s, kind)
        for queue in self.subscribers.get(s.session_id, ()):
            if queue.empty():
                queue.put_nowait(None)

    def create(self, scope_id=None, title=""):
        scope = self.scopes.get(scope_id) if scope_id else None
        s = SessionSnapshot(session_id=new_id(), title=title or "", scope=scope)
        self.save(s)
        self.sessions[s.session_id] = s
        return s

    def session(self, sid):
        if sid not in self.sessions:
            path = self.directory / (checked_id(sid) + ".json")
            s = SessionSnapshot.model_validate_json(path.read_bytes())
            for run in s.runs:
                if run.status in ("running", "waiting_decision"):
                    run.status = "interrupted"
            for msg in s.messages:
                if msg.status in {"merged", "received"}:
                    msg.status, msg.error = "failed", "服务重启，请重试此条输入。"
            self.save(s)
            self.sessions[sid] = s
        return self.sessions[sid]

    def document(self, s, title, text):
        doc = Document(doc_id=new_id(), title=title, text=text)
        s.docs.append(doc)
        self.save(s)
        return doc.doc_id

    def track(self, coro):
        task = asyncio.create_task(coro)
        self.workers.add(task)
        task.add_done_callback(self.workers.discard)
        return task

    def cancel_learning(self, s, *, stop=False):
        previous = self.turns.pop(s.session_id, None)
        if previous and previous[0].status == "received":
            previous[1].cancel()
            previous[0].status = "merged"
        if stop:
            for pending in s.messages:
                if pending.status in {"merged", "received"}:
                    pending.status = "interrupted"

    def start(self, s, msg):
        self.cancel_learning(s)
        receipt = {}
        if s.intent_version and msg.role == "user" and revision.revision(msg.text):
            receipt["revision_of"] = s.intent_version
        self.event(s, "message.received", msg_id=msg.msg_id, **receipt)
        self.turns[s.session_id] = (msg, self.track(self.run_lrv_turn(s, msg)))

    def receive(self, s, text, client_msg_id=None, run_id=None):
        if client_msg_id:
            for m in s.messages:
                if m.client_msg_id == client_msg_id:
                    return m
        msg = Message(
            msg_id=new_id(),
            text=text,
            client_msg_id=client_msg_id,
            role="system" if run_id else "user",
            run_id=run_id,
        )
        s.messages.append(msg)
        self.save(s)
        self.start(s, msg)
        return msg

    _MERGED_FAIL_PREFIX = "与下条合并失败："

    def _pending_batch(self, s, msg):
        idx = next((i for i, m in enumerate(s.messages) if m is msg), None)
        if idx is None:
            return [msg]
        batch = []
        for m in reversed(s.messages[:idx]):
            if m.role == "user" and m.status == "merged":
                batch.append(m)
            else:
                break
        batch.reverse()
        batch.append(msg)
        return batch

    def retry(self, s, msg_id):
        idx = next((i for i, m in enumerate(s.messages) if m.msg_id == msg_id), None)
        msg = s.messages[idx] if idx is not None else None
        if not msg or msg.status != "failed":
            raise ValueError("仅可重试失败的输入")
        for m in reversed(s.messages[:idx]):
            if m.role == "user" and m.status == "failed" and m.error.startswith(self._MERGED_FAIL_PREFIX):
                m.status, m.error = "merged", ""
            else:
                break
        msg.status, msg.error = "received", ""
        self.start(s, msg)
        return msg

    def checkpoint(self, s, msg):
        if (
            msg.status != "received"
            or self.turns.get(s.session_id, (None,))[0] is not msg
        ):
            raise asyncio.CancelledError

    def context(self, s, msg, observations, read_ids):
        extra = {}
        if s.current_artifact:
            artifact = s.current_artifact
            extra["delivered_artifact"] = {
                **artifact.model_dump(include={"intent_version", "summary", "artifact_ref"}),
                "content_excerpt": (artifact.artifact_content or "")[:2000],
                "revision_guidance": "原后端可读取完整原稿。局部修订继承此版，替换条款时使用原 ID 并保留其余约束。",
            }
        messages = s.messages
        if len(messages) > 8 and (s.ledger.confirmed or s.ledger.domain_rules):
            first_user = next((m for m in messages if m.role == "user"), None)
            messages = messages[-8:]
            if first_user is not None and first_user not in messages:
                messages = [first_user, *messages]
        pending_batch = [m for m in self._pending_batch(s, msg) if m.role == "user"]
        query_text = "\n".join(m.text for m in pending_batch) or msg.text
        matched_excerpts = preselect_excerpts(s.docs, query_text, max_total_chars=4200) if s.docs else []
        return {
            **extra,
            "trigger": msg.model_dump(),
            "pending_user_messages": [m.model_dump() for m in pending_batch],
            "messages": [m.model_dump() for m in messages],
            "scope": s.scope.model_dump() if s.scope else None,
            "ledger": s.ledger.model_dump(),
            "previous_brief": s.briefs[-1].model_dump(
                include={"intent_version", "mode", "goal", "delta_from_prev", "done_when"}
            ) if s.briefs else None,
            "runs": [r.model_dump() for r in s.runs],
            "progress": [e.data for e in s.events if e.kind == "backend.progress"][-4:],
            "documents": [doc_outline(d) for d in s.docs],
            "matched_doc_excerpts": matched_excerpts,
            "observations": list(observations),
            "read_doc_ids": sorted(read_ids),
        }

    async def run_lrv_turn(self, s, msg):
        lock = self.locks.setdefault(s.session_id, asyncio.Lock())
        try:
            # A prior brief may still be receiving its adapter acknowledgement.
            async with lock:
                self.checkpoint(s, msg)
            step = await self.learn(s, msg)
            async with lock:
                self.checkpoint(s, msg)
                await self.commit_and_route(s, msg, step)
            return "replied"
        except asyncio.CancelledError:
            return "interrupted"
        except Exception as exc:
            if msg.status in {"merged", "interrupted"}:
                return "interrupted"
            msg.status = "failed"
            msg.error = (
                str(exc)
                if isinstance(exc, ModelError)
                else f"本轮处理失败（{type(exc).__name__}），可重试。"
            )
            for pending in self._pending_batch(s, msg):
                if pending is not msg and pending.status == "merged":
                    pending.status = "failed"
                    pending.error = self._MERGED_FAIL_PREFIX + msg.error
            self.event(s, "turn.failed", msg_id=msg.msg_id, error=msg.error)
            return "failed"

    async def learn(self, s, msg):
        observations, read_ids = [], set()
        conflict = ""
        verified = False
        missing_doc = False

        def validate_step(step):
            if not discussion_only(msg.text):
                revision.validate_revision(s, msg, step)
            candidate = apply_patch(s.ledger, step.ledger_patch, msg.msg_id)
            if step.next_action.startswith("dispatch_") and not discussion_only(
                msg.text
            ):
                compile_brief(
                    s.model_copy(update={"ledger": candidate}),
                    step.next_action.removeprefix("dispatch_"),
                    step.delta_from_prev,
                    step.done_when,
                )

        for index in range(MAX_INNER_LOOPS):
            self.checkpoint(s, msg)
            self.event(
                s, "lrv.status", stage="lrv_step", loop=index + 1, msg_id=msg.msg_id
            )
            context = self.context(s, msg, observations, read_ids)
            step = await call_llm_with_retry(
                self.llm, "lrv_step", context, LRVStepOutput, validate_step
            )
            self.checkpoint(s, msg)
            if missing_doc:
                break
            if step.next_action == "read_more_doc":
                doc = next(
                    (d for d in s.docs if d.doc_id == step.requested_doc_id), None
                )
                if not doc or doc.doc_id in read_ids:
                    observations.append("没有更多可读资料，请补充依据。")
                    missing_doc = True
                    continue
                read_ids.add(doc.doc_id)
                query_text = "\n".join(m["text"] for m in context["pending_user_messages"]) or msg.text
                excerpt = extract_relevant_excerpt(doc, query_text, max_chars=4000)
                observations.append(f"[已读资料 {doc.doc_id} · {doc.title}]\n{excerpt}")
                continue
            if step.next_action in {
                "dispatch_draft",
                "dispatch_execute",
                "verify_cases",
            }:
                candidate = apply_patch(s.ledger, step.ledger_patch, msg.msg_id)
                if s.scope and s.scope.golden_cases and not verified:
                    self.event(
                        s,
                        "lrv.status",
                        stage="v_case_check",
                        loop=index + 1,
                        msg_id=msg.msg_id,
                    )
                    verify = await call_llm_with_retry(
                        self.llm,
                        "v_case_check",
                        {
                            "scope": context["scope"],
                            "trigger": context["trigger"],
                            "observations": context["observations"],
                            "step": step.model_dump(),
                            "candidate_ledger": candidate.model_dump(),
                        },
                        CaseVerifyOutput,
                    )
                    self.checkpoint(s, msg)
                    missing = {c.id for c in s.scope.golden_cases} - set(
                        verify.checked_case_ids
                    )
                    if not verify.passed or verify.violations or missing:
                        conflict = "；".join(
                            f"{v.case_id}：{v.conflict}（建议：{v.suggested_fix}）"
                            for v in verify.violations
                        ) or "案例未核验通过：" + "、".join(sorted(missing))
                        observations.append("[V 案例撞击失败] " + conflict)
                        verified = False
                        continue
                    verified, conflict = True, ""
                    if step.next_action == "verify_cases":
                        observations.append(
                            "[V 案例撞击通过] " + "、".join(verify.checked_case_ids)
                        )
                        continue
                if step.next_action == "verify_cases":
                    observations.append("没有新的案例信息，请确认下一步。")
                    break
            if conflict:
                break
            return step
        detail = conflict or (
            observations[-1] if observations else "仍有需要确认的缺口"
        )
        # A candidate that failed V cannot become a confirmed rule.
        patch = LedgerPatch(open_gaps=[detail]) if conflict else step.ledger_patch
        suffix = "\n待确认：" + detail[: max(500, 995 - len(step.feynman_restate))]
        return step.model_copy(
            update={
                "next_action": "reply_human_only",
                "ledger_patch": patch,
                "scope_proposal": None,
                "feynman_restate": step.feynman_restate[: 1000 - len(suffix)] + suffix,
            }
        )

    async def commit_and_route(self, s, msg, step):
        action = step.next_action
        if discussion_only(msg.text):
            action = "reply_human_only"
        active = next(
            (
                r
                for r in reversed(s.runs)
                if r.status in {"running", "waiting_decision"}
            ),
            None,
        )
        if active and step.backend_impact == "none" and action.startswith("dispatch_"):
            action = "reply_human_only"
        target = next(
            (
                r
                for r in reversed(s.runs)
                if r.status == "waiting_decision"
                and r.intent_version == s.intent_version
                and (not msg.run_id or r.run_id == msg.run_id)
            ),
            None,
        )
        ledger = apply_patch(s.ledger, step.ledger_patch, msg.msg_id)
        probe = s.model_copy(update={"ledger": ledger})
        brief = None
        if action.startswith("dispatch_"):
            brief = compile_brief(
                probe,
                action.removeprefix("dispatch_"),
                step.delta_from_prev,
                step.done_when,
            )
            if step.backend_impact == "parallel" and not (
                s.current_artifact and (
                    revision.revision(msg.text) or step.ledger_patch.replace_confirmed
                )
            ):
                brief.supersedes_version = None
            elif step.backend_impact == "supersede" and active:
                brief.supersedes_version = active.intent_version
        s.ledger = ledger
        for pending in self._pending_batch(s, msg):
            pending.status = "replied"
        reply = Message(
            msg_id=new_id(),
            role="assistant",
            text=step.feynman_restate,
            status="replied",
        )
        s.messages.append(reply)
        self.event(s, "message.replied", msg_id=msg.msg_id, text=reply.text)
        self.event(s, "ledger.updated", msg_id=msg.msg_id)
        if step.scope_proposal and s.scope:
            s.scope_proposal = PendingProposal(
                proposal_id=new_id(), **step.scope_proposal.model_dump()
            )
            self.event(s, "scope.proposed", **s.scope_proposal.model_dump())
        if action == "reply_backend_decision" and target:
            if await self.adapter.reply_decision(target, step.decision_answer):
                target.status = "running"
                self.event(s, "backend.resumed", run_id=target.run_id)
                return
            await self.adapter.interrupt(target)
            target.status = "interrupted"
            s.ledger = apply_patch(
                s.ledger,
                LedgerPatch(
                    add_confirmed=[step.decision_answer], open_gaps=s.ledger.open_gaps
                ),
                msg.msg_id,
            )
            brief = compile_brief(
                s.model_copy(),
                s.briefs[-1].mode,
                step.delta_from_prev or step.decision_answer,
                step.done_when,
            )
        if brief is None:
            if s.pending_dispatch is not None:
                s.pending_dispatch = None
                self.event(s, "dispatch.cleared")
            return
        policy = self.store.get().dispatch_policy if self.store is not None else "auto"
        needs_confirm = policy == "align_only" or (
            policy == "confirm_execute" and brief.mode == "execute"
        )
        if needs_confirm:
            s.pending_dispatch = PendingDispatch(
                dispatch_id=new_id(),
                mode=brief.mode,
                backend_impact=step.backend_impact,
                brief=brief,
                summary=step.feynman_restate[:240],
            )
            self.event(
                s,
                "dispatch.pending",
                dispatch_id=s.pending_dispatch.dispatch_id,
                intent_version=brief.intent_version,
                mode=brief.mode,
                goal=brief.goal,
            )
            return
        s.pending_dispatch = None
        await self._launch_brief(s, brief, step.backend_impact, active)

    async def _launch_brief(self, s, brief, backend_impact, active=None):
        if active is None:
            active = next(
                (
                    r
                    for r in reversed(s.runs)
                    if r.status in {"running", "waiting_decision"}
                ),
                None,
            )
        if (
            active
            and backend_impact == "supersede"
            and active.status != "interrupted"
        ):
            if await self.adapter.interrupt(active):
                active.status = "interrupted"
        run = await self.adapter.submit(brief)
        s.briefs.append(brief)
        s.intent_version = brief.intent_version
        if s.current_artifact:
            s.historical_artifacts.append(s.current_artifact)
            s.current_artifact = None
        s.runs.append(run)
        self.event(
            s, "backend.started", run_id=run.run_id, intent_version=run.intent_version
        )
        self.track(self.consume(s, run))
        return run

    async def confirm_dispatch(self, s, dispatch_id):
        async with self.locks.setdefault(s.session_id, asyncio.Lock()):
            pending = s.pending_dispatch
            if not pending or pending.dispatch_id != dispatch_id:
                raise ValueError("待确认派工已失效")
            brief = pending.brief.model_copy(
                update={
                    "intent_version": s.intent_version + 1,
                    "supersedes_version": s.intent_version or None
                    if pending.backend_impact != "parallel"
                    else pending.brief.supersedes_version,
                }
            )
            s.pending_dispatch = None
            return await self._launch_brief(s, brief, pending.backend_impact)

    def cancel_dispatch(self, s, dispatch_id):
        pending = s.pending_dispatch
        if not pending or pending.dispatch_id != dispatch_id:
            raise ValueError("待确认派工已失效")
        s.pending_dispatch = None
        self.event(s, "dispatch.cancelled", dispatch_id=dispatch_id)
        return True

    async def consume(self, s, run):
        try:
            async for event in self.adapter.events(run):
                async with self.locks.setdefault(s.session_id, asyncio.Lock()):
                    if (
                        event.run_id != run.run_id
                        or event.intent_version != run.intent_version
                    ):
                        continue
                    if event.kind == "artifact_ready":
                        if (
                            run.status == "interrupted"
                            and run.intent_version == s.intent_version
                        ):
                            continue
                        run.status = "completed"
                        kind = receive_artifact(s, event)
                        data = event.model_dump(exclude={"kind"})
                        if kind == "artifact.historical":
                            data["notice"] = (
                                f"这是改口前 v{event.intent_version} 的结果，已归档为历史。"
                            )
                        self.event(s, kind, **data)
                    elif event.kind == "need_decision":
                        if (
                            run.intent_version == s.intent_version
                            and run.status == "running"
                        ):
                            run.status = "waiting_decision"
                            self.receive(
                                s,
                                event.question + "\n" + (event.context or ""),
                                run_id=run.run_id,
                            )
                    else:
                        if event.kind in ("failed", "interrupted"):
                            run.status = event.kind
                        self.event(
                            s,
                            "backend.progress",
                            **event.model_dump(exclude={"kind"}),
                            status=run.status,
                        )
        except Exception as exc:
            run.status = "failed"
            self.event(
                s,
                "backend.progress",
                run_id=run.run_id,
                status="failed",
                summary=f"读取后端事件失败（{type(exc).__name__}）",
            )

    async def retry_backend(self, s, run_id):
        async with self.locks.setdefault(s.session_id, asyncio.Lock()):
            latest = s.runs[-1] if s.runs else None
            if (not latest or latest.run_id != run_id or latest.status != "failed"
                    or not s.briefs or s.briefs[-1].intent_version != latest.intent_version):
                raise ValueError("仅可重试当前失败的后端运行")
            run = await self.adapter.submit(s.briefs[-1])
            s.runs.append(run)
            self.event(s, "backend.started", run_id=run.run_id, intent_version=run.intent_version)
            self.track(self.consume(s, run))
            return run

    async def stop(self, s, run_id=None):
        self.cancel_learning(s, stop=True)
        self.event(s, "turn.stopped")
        async with self.locks.setdefault(s.session_id, asyncio.Lock()):
            run = next(
                (
                    r
                    for r in reversed(s.runs)
                    if r.status in {"running", "waiting_decision"}
                    and (not run_id or r.run_id == run_id)
                ),
                None,
            )
            if not run or not await self.adapter.interrupt(run):
                return False
            run.status = "interrupted"
            self.event(
                s,
                "backend.progress",
                run_id=run.run_id,
                status="interrupted",
                summary="后端已停止",
            )
            return True

    def confirm_proposal(self, s, proposal_id):
        proposal = s.scope_proposal
        if not proposal or proposal.proposal_id != proposal_id or not s.scope:
            raise ValueError("提案已失效")
        if self.scopes.get(s.scope.scope_id) != s.scope:
            raise ValueError("工作范围已更新，请重新核对提案")
        s.scope = self.scopes.apply_scope_patch(s.scope.scope_id, proposal.patch)
        s.scope_proposal = None
        self.event(s, "ledger.updated", scope_id=s.scope.scope_id)
        return s.scope

    async def close(self):
        for _, turn in list(self.turns.values()):
            turn.cancel()
        await self.adapter.close()
        tasks = list(self.workers)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.llm.close()

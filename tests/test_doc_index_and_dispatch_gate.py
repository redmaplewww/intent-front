"""Unit & API tests for large-document section excerpting and explicit dispatch confirmation gate."""
from __future__ import annotations

import asyncio
from fastapi.testclient import TestClient

from intent_front.backends.mock import MockBackendAdapter
from intent_front.config import SettingsStore
from intent_front.doc_index import doc_outline, extract_relevant_excerpt, preselect_excerpts
from intent_front.lrv_loop import IntentFrontService
from intent_front.models import Document
from intent_front.server import create_app


def _make_large_doc() -> Document:
    sections = [
        "# 系统总览与核心原则\n1. 零接触 L3 凭据\n2. 进度三层不合并\n",
    ]
    for i in range(1, 25):
        sections.append(f"## 第 {i} 节 · 常规模块说明\n" + ("这是常规背景填充内容，用于模拟超长技术文档。" * 35) + "\n")
    sections.append(
        "## R1-6 同步盘禁令与文件池墓碑\n"
        "严禁把 hub.duckdb 和工作区放入百度网盘同步盘；文件池 deleted_uids 墓碑必须允许用户从远端清单显式重新取回。\n"
    )
    sections.append(
        "## G02 记忆双写冲突\n"
        "MapleMeM 与内置 memory_compiler 同时写入 .agents/ 导致覆盖，须收口为单一真相源。\n"
    )
    return Document(doc_id="doc-big", title="大文档规范.md", text="\n".join(sections))


def test_large_doc_outline_and_relevant_excerpt():
    doc = _make_large_doc()
    assert len(doc.text) > 15000
    outline = doc_outline(doc)
    assert outline["doc_id"] == "doc-big"
    assert outline["chars"] == len(doc.text)
    assert len(outline["sections"]) <= 12

    excerpt = extract_relevant_excerpt(doc, "把 hub.duckdb 和 deleted_uids 放同步盘行不行？", max_chars=2400)
    assert len(excerpt) <= 2500
    assert "hub.duckdb" in excerpt
    assert "deleted_uids" in excerpt
    assert "零接触 L3 凭据" in excerpt
    assert "按需节选" in excerpt

    pre = preselect_excerpts([doc], "MapleMeM 记忆双写冲突怎么收口？", max_total_chars=2600)
    assert len(pre) == 1
    assert "MapleMeM" in pre[0]["excerpt"]
    assert len(pre[0]["excerpt"]) <= 2300


def test_dispatch_gate_confirm_execute_and_cancel(tmp_path):
    class ExecuteLLM:
        async def infer(self, stage, context, schema):
            return {
                "thought_summary": "ready to execute",
                "ledger_patch": {"goal": "执行导航瘦身", "add_confirmed": ["积分与锁机降级为插件"]},
                "feynman_restate": "已准备好执行导航瘦身，等待确认后派发后端。",
                "next_action": "dispatch_execute",
                "backend_impact": "supersede",
                "done_when": "导航项收敛完成",
            }

        async def close(self):
            pass

    async def scenario():
        store = SettingsStore(tmp_path)
        assert store.get().dispatch_policy == "confirm_execute"
        adapter = MockBackendAdapter(store.get(), tmp_path)
        service = IntentFrontService(tmp_path, ExecuteLLM(), adapter, store=store)
        s = service.create(title="gate-test")
        service.receive(s, "这批一起改掉吧", "c-exec-1")
        await asyncio.gather(*list(service.workers), return_exceptions=True)
        # Must NOT auto-launch execute run under confirm_execute!
        assert len(s.runs) == 0
        assert s.pending_dispatch is not None
        assert s.pending_dispatch.mode == "execute"
        assert s.pending_dispatch.brief.goal == "执行导航瘦身"
        did = s.pending_dispatch.dispatch_id

        # Cancel clears pending dispatch with zero runs
        service.cancel_dispatch(s, did)
        assert s.pending_dispatch is None
        assert len(s.runs) == 0

        # Trigger again and confirm -> launches backend run!
        service.receive(s, "确认按方案执行", "c-exec-2")
        await asyncio.gather(*list(service.workers), return_exceptions=True)
        assert s.pending_dispatch is not None
        run = await service.confirm_dispatch(s, s.pending_dispatch.dispatch_id)
        await asyncio.gather(*list(service.workers), return_exceptions=True)
        assert s.pending_dispatch is None
        assert len(s.runs) == 1 and s.runs[0].run_id == run.run_id
        assert s.intent_version == 1

    asyncio.run(scenario())


def test_align_only_holds_even_draft_and_api_confirm(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        r = client.put("/v1/intent-front/settings", json={
            "llm_provider": "demo",
            "backend_adapter": "mock",
            "dispatch_policy": "align_only",
        })
        assert r.status_code == 200
        assert r.json()["dispatch_policy"] == "align_only"

        sid = client.post("/v1/intent-front/sessions", json={"title": "align-only"}).json()["session_id"]
        assert client.post(
            f"/v1/intent-front/sessions/{sid}/messages",
            json={"client_msg_id": "m-ao-1", "text": "帮我起草交接单"},
        ).status_code == 202

        # Wait for demo LRV turn to settle
        snap = None
        for _ in range(80):
            snap = client.get(f"/v1/intent-front/sessions/{sid}").json()
            if snap["messages"] and snap["messages"][0]["status"] == "replied":
                break
        assert snap["runs"] == []
        assert snap["pending_dispatch"] is not None
        did = snap["pending_dispatch"]["dispatch_id"]

        # Export brief works even while dispatch is pending!
        exported = client.get(f"/v1/intent-front/sessions/{sid}/brief/export").json()
        assert exported["source"] == "pending_brief"
        assert "起草交接单" in exported["markdown"]

        # Confirm via HTTP API -> launches mock backend!
        confirmed = client.post(
            f"/v1/intent-front/sessions/{sid}/dispatch/confirm",
            json={"dispatch_id": did},
        )
        assert confirmed.status_code == 202
        snap2 = client.get(f"/v1/intent-front/sessions/{sid}").json()
        assert snap2["pending_dispatch"] is None
        assert len(snap2["runs"]) == 1

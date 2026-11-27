"""Minimal HTTP/SSE Webhook Agent example for Intent Front (`http_webhook` adapter).

Run:
    uvicorn examples.webhook_agent_example:app --host 127.0.0.1 --port 9001

Then in Intent Front Settings:
    Backend Adapter: http_webhook
    Webhook URL:     http://127.0.0.1:9001/run
    Interrupt URL:   http://127.0.0.1:9001/stop
"""

from __future__ import annotations

import asyncio
import html
import json
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import StreamingResponse

app = FastAPI(title="Intent Front Example Webhook Agent")
stopped_runs: set[str] = set()


def render_html_deliverable(brief: dict[str, Any]) -> str:
    goal = html.escape(str(brief.get("goal", "")))
    version = brief.get("intent_version", 1)
    must_keep = "".join(
        f"<li>{html.escape(str(item))}</li>" for item in brief.get("must_keep", [])
    )
    do_not = "".join(
        f"<li>{html.escape(str(item))}</li>" for item in brief.get("do_not", [])
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>{goal} (v{version})</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 20px; color: #1f2937; }}
  h1 {{ font-size: 18px; margin: 0 0 12px; }}
  .card {{ border: 1px solid #d1d5db; border-radius: 10px; padding: 14px; margin-bottom: 12px; }}
  .bad {{ border-color: #fca5a5; background: #fef2f2; }}
</style>
</head>
<body>
  <h1>{goal} <small>(IntentBrief v{version})</small></h1>
  <div class="card">
    <strong>必须遵守（must_keep）</strong>
    <ul>{must_keep or "<li>无</li>"}</ul>
  </div>
  <div class="card bad">
    <strong>严禁事项（do_not）</strong>
    <ul>{do_not or "<li>无</li>"}</ul>
  </div>
</body>
</html>"""


@app.post("/run")
async def run_brief(
    request: Request,
    x_intent_run: str | None = Header(default=None),
):
    brief = await request.json()
    run_id = x_intent_run or "unknown"

    async def stream():
        version = brief.get("intent_version", 1)
        msg1 = json.dumps({"summary": f"Webhook Agent 已接单 v{version}，正在分析约束…"}, ensure_ascii=False)
        yield f"event: progress\ndata: {msg1}\n\n"
        await asyncio.sleep(0.8)
        if run_id in stopped_runs:
            yield f"event: interrupted\ndata: {json.dumps({'summary': '远端任务已响应停止请求'}, ensure_ascii=False)}\n\n"
            return
        yield f"event: progress\ndata: {json.dumps({'summary': '正在生成单文件 HTML 成品…'}, ensure_ascii=False)}\n\n"
        await asyncio.sleep(0.6)
        payload = {
            "summary": f"Webhook Agent 已交付 v{brief.get('intent_version')}：{brief.get('goal', '')[:40]}",
            "content": render_html_deliverable(brief),
        }
        yield f"event: artifact_ready\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/stop")
async def stop_run(request: Request):
    body = await request.json()
    run_id = body.get("run_id")
    if run_id:
        stopped_runs.add(str(run_id))
    return {"stopped": True, "run_id": run_id}

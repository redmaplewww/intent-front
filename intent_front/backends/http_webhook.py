import asyncio
import json
import httpx
from ..llm import async_client

from .base import ManagedAdapter


async def sse(response):
    event, data = "", []
    async for line in response.aiter_lines():
        if not line:
            if data:
                yield event, json.loads("\n".join(data))
            event, data = "", []
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if data:
        yield event, json.loads("\n".join(data))


class WebhookAdapter(ManagedAdapter):
    def headers(self, job):
        token = self.settings.backend_token.get_secret_value()
        return {"X-Intent-Run": job.ref.run_id, **({"Authorization": "Bearer " + token} if token else {})}

    async def execute(self, job):
        job.emit("progress", summary="正在提交远程简报")
        async with async_client(timeout=self.settings.backend_timeout) as client:
            async with client.stream("POST", self.settings.backend_webhook_url, headers=self.headers(job),
                                     json=job.brief.model_dump()) as response:
                response.raise_for_status()
                if "text/event-stream" in response.headers.get("content-type", ""):
                    async for kind, item in sse(response):
                        if self.forward(job, kind, item):
                            return
                else:
                    item = json.loads(await response.aread())
                    if self.forward(job, "", item):
                        return
        raise ValueError("远程响应缺少交付或决策事件")

    def forward(self, job, kind, item):
        kind = item.get("kind", kind or "artifact_ready")
        if kind in {"artifact_ready", "artifact.ready"}:
            job.deliver(item.get("summary", "远程交付"), item.get("content", item.get("artifact_content", "")), local_files=False)
            return True
        if kind == "need_decision":
            job.emit(kind, question=item["question"], context=item.get("context", ""))
            return True
        if kind in {"failed", "interrupted"}:
            job.emit(kind, summary=item.get("summary", kind))
            return True
        job.emit("progress", summary=item.get("summary", "远程任务执行中"))
        return False

    async def interrupt(self, run):
        job = self.jobs.get(run.run_id)
        stopped = await super().interrupt(run)
        if stopped and self.settings.backend_interrupt_url:
            try:
                async with async_client(timeout=3) as client:
                    await client.post(self.settings.backend_interrupt_url, headers=self.headers(job),
                                      json=run.model_dump())
            except httpx.RequestError:
                pass
        return stopped

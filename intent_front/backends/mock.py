import asyncio
from .base import ManagedAdapter


class MockBackendAdapter(ManagedAdapter):
    async def execute(self, job):
        job.emit("progress", summary="演示后端已收到简报")
        await asyncio.sleep(0.1)
        job.deliver("本地演示草稿", job.brief.goal + "\n" + "\n".join(job.brief.must_keep))

import asyncio
import json
import os
from pathlib import Path

from .base import ManagedAdapter, resolve_executable
from .process import owned_process
from ..scope import atomic_json


class CommandAdapter(ManagedAdapter):
    async def lines(self, job, args, payload):
        brief_file = job.directory / f"brief-{job.ref.run_id}.json"
        atomic_json(brief_file, job.brief.model_dump())
        env = {**os.environ, "INTENT_BRIEF_FILE": str(brief_file.resolve())}
        args = [arg.replace("{brief_file}", str(brief_file.resolve())).replace("{workspace}", str(job.directory.resolve()))
                for arg in args]
        exe = resolve_executable(args[0])
        if not exe:
            raise FileNotFoundError("CLI")
        async with owned_process([exe, *args[1:]], cwd=job.directory, env=env,
                                 stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                 stderr=asyncio.subprocess.STDOUT, limit=2 * 1024 * 1024) as proc:
            job.emit("progress", summary=f"{Path(exe).name} 已启动")
            proc.stdin.write(payload.encode("utf8"))
            await proc.stdin.drain()
            proc.stdin.close()
            async for line in proc.stdout:
                yield line.decode("utf8", errors="replace").rstrip()
            if await proc.wait():
                raise RuntimeError("CLI 返回非零状态")

    async def execute(self, job):
        args = list(self.settings.backend_command)
        if self.settings.backend_cli_path:
            args = [self.settings.backend_cli_path, *args[1:]]
        output = ""
        async for line in self.lines(job, args, job.brief.model_dump_json()):
            if line.strip():
                output = line
                job.emit("progress", summary=line[:240])
        files = [p for p in job.directory.rglob("*") if p.suffix.lower() in {".html", ".htm", ".md", ".txt"}
                 and not any(part.startswith(".") for part in p.relative_to(job.directory).parts) and p.is_file()]
        if files:
            output = str(max(files, key=lambda p: p.stat().st_mtime_ns).relative_to(job.directory))
        job.deliver("命令已完成", output)

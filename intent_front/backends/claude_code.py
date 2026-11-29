import json
from contextlib import aclosing
from .cli_command import CommandAdapter
from ..scope import atomic_json


class ClaudeAdapter(CommandAdapter):
    async def execute(self, job):
        binding = job.directory / ".claude-session.json"
        args = [self.settings.backend_cli_path or "claude", "-p", "--output-format", "stream-json", "--verbose"]
        if binding.is_file():
            args += ["--resume", json.loads(binding.read_bytes())]
        elif job.target_host_session_id:
            args += ["--resume", job.target_host_session_id]
        if self.settings.backend_model:
            args += ["--model", self.settings.backend_model]
        prompt = job.brief.model_dump_json() + "\n在当前目录写入单文件成品，完成时返回相对路径。"
        result = None
        async with aclosing(self.lines(job, args, prompt)) as lines:
            async for line in lines:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("session_id"):
                    atomic_json(binding, record["session_id"])
                kind = record.get("type")
                if kind == "result":
                    if record.get("is_error"):
                        raise RuntimeError("Claude 执行失败")
                    result = record.get("result", "")
                elif kind == "assistant":
                    for block in record.get("message", {}).get("content", []):
                        if block.get("type") in ("text", "tool_use"):
                            job.emit("progress", summary=(block.get("name") or block.get("text") or "处理请求")[:240])
                elif kind == "system":
                    job.emit("progress", summary="Claude " + str(record.get("subtype", "就绪")))
        if result is None:
            raise RuntimeError("缺少 Claude result")
        job.deliver("Claude 已交付", result)

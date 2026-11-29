import asyncio
import json
from contextlib import aclosing, suppress

from .base import ExecutorReply, ManagedAdapter, resolve_executable
from ..scope import atomic_json


async def read_turn(handle, job):
    final = fallback = None
    completed = False
    labels = {"commandExecution": "命令执行", "fileChange": "文件更新",
              "mcpToolCall": "工具调用", "agentMessage": "生成回复"}
    async with aclosing(handle.stream()) as stream:
        async for event in stream:
            if event.method in {"item/started", "item/completed"}:
                item = event.payload.item.model_dump(mode="json", by_alias=True)
                kind = item.get("type", "")
                if kind in labels:
                    stage = "开始" if event.method == "item/started" else "完成"
                    job.emit("progress", summary=stage + labels[kind])
                if kind == "agentMessage" and event.method == "item/completed":
                    if item.get("phase") == "final_answer":
                        final = item.get("text")
                    elif item.get("phase") is None:
                        fallback = item.get("text")
            elif event.method == "turn/completed":
                completed = event.payload.turn.status.value == "completed"
    if not completed or not (final or fallback):
        raise RuntimeError("Codex 未交付最终正文")
    return ExecutorReply.model_validate_json(final or fallback)


class CodexBackendAdapter(ManagedAdapter):
    def __init__(self, settings, data_root):
        super().__init__(settings, data_root)
        self.answers = {}

    async def reply_decision(self, run, answer):
        future = self.answers.get(run.run_id)
        if future is None or future.done():
            return False
        future.set_result(answer)
        return True

    async def execute(self, job):
        from openai_codex import ApprovalMode, AsyncCodex, CodexConfig, Sandbox
        cwd = str(job.cwd.resolve())
        binary = resolve_executable("codex", self.settings.backend_cli_path)
        config = CodexConfig(cwd=cwd, codex_bin=binary, config_overrides=("mcp_servers={}", "plugins={}"))
        options = dict(cwd=cwd, sandbox=Sandbox.workspace_write, approval_mode=ApprovalMode.deny_all,
                       developer_instructions="按简报交付。修订时继承任务目录内的原稿。单文件 HTML、Markdown 或文本写入当前目录，在 content 返回相对路径；短文本可直接返回正文。")
        if self.settings.backend_model:
            options["model"] = self.settings.backend_model
        binding = job.directory / ".codex-thread.json"
        job.emit("progress", summary="正在连接 Codex")
        async with AsyncCodex(config) as client:
            thread = None
            if binding.is_file():
                thread = await client.thread_resume(json.loads(binding.read_bytes()), **options)
                job.emit("progress", summary="已恢复原 Codex 线程")
            elif job.target_host_session_id:
                try:
                    thread = await client.thread_resume(job.target_host_session_id, **options)
                except Exception:
                    job.emit("progress", summary="原 Codex 会话不可用，将在任务目录启动新线程")
                else:
                    job.emit("progress", summary="已接入原 Codex 会话")
            if thread is None:
                thread = await client.thread_start(ephemeral=False, **options)
                job.emit("progress", summary="已建立持久 Codex 线程")
            prompt = job.brief.model_dump_json()
            while True:
                handle = await thread.turn(prompt, output_schema=ExecutorReply.model_json_schema())
                try:
                    atomic_json(binding, thread.id)
                    job.emit("progress", summary="Codex 已接单，正在执行本轮简报")
                    reply = await read_turn(handle, job)
                except asyncio.CancelledError:
                    with suppress(Exception):
                        await asyncio.wait_for(handle.interrupt(), 3)
                    raise
                if reply.kind == "artifact_ready":
                    job.emit("progress", summary="正在读取并归档交付正文")
                    job.deliver(reply.summary, reply.content)
                    return
                future = asyncio.get_running_loop().create_future()
                self.answers[job.ref.run_id] = future
                try:
                    job.emit("need_decision", question=reply.question, context=reply.summary)
                    prompt = await future
                finally:
                    self.answers.pop(job.ref.run_id, None)

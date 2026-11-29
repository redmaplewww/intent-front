"""A running job keeps its adapter when the user changes settings."""
from importlib.util import find_spec
from urllib.parse import urlsplit
import httpx
from ..llm import async_client
from .base import resolve_executable
from .codex import CodexBackendAdapter
from .claude_code import ClaudeAdapter
from .openai_compat import OpenAIAdapter
from .http_webhook import WebhookAdapter
from .cli_command import CommandAdapter
from .mock import MockBackendAdapter

REGISTRY = dict(codex=CodexBackendAdapter, claude_code=ClaudeAdapter, openai_compat_agent=OpenAIAdapter,
                http_webhook=WebhookAdapter, cli_command=CommandAdapter, mock=MockBackendAdapter)


def create_adapter(settings, data_root):
    return REGISTRY[settings.backend_adapter](settings, data_root)


async def probe_backend(settings):
    kind = settings.backend_adapter
    if kind == "mock":
        return {"ok": True, "detail": "本地演示可用"}
    if kind in {"codex", "claude_code", "cli_command"}:
        command = {"codex": "codex", "claude_code": "claude",
                   "cli_command": next(iter(settings.backend_command), "")}[kind]
        found = bool(resolve_executable(command, settings.backend_cli_path))
        if kind == "codex":
            found = found and find_spec("openai_codex") is not None
        return {"ok": found, "detail": "已找到所需程序" if found else "未找到 CLI 或所需 SDK"}
    webhook = kind == "http_webhook"
    url = settings.backend_webhook_url if webhook else settings.backend_base_url.rstrip("/") + "/models"
    if urlsplit(url).scheme not in ("https", "http"):
        return {"ok": False, "detail": "需要 HTTP(S) 服务地址"}
    secret = (settings.backend_token if webhook else settings.backend_api_key).get_secret_value()
    try:
        async with async_client(timeout=8) as client:
            response = await client.request("OPTIONS" if webhook else "GET", url,
                headers={"Authorization": "Bearer " + secret} if secret else {})
        return {"ok": response.is_success or (webhook and response.status_code == 405),
                "detail": f"服务探测 HTTP {response.status_code}（未派工）"}
    except httpx.HTTPError:
        return {"ok": False, "detail": "连接失败"}


class AdapterRouter:
    def __init__(self, store, root, registry=None):
        self.registry = registry
        self.store, self.root = store, root
        self.owners = {}

    async def submit(self, brief):
        settings = self.store.get()
        adapter = create_adapter(settings, self.root)
        target = {}
        if self.registry and settings.backend_reuse_host_session and settings.backend_adapter in {"codex", "claude_code"}:
            target = self.registry.execution_target(brief.session_id, settings.backend_adapter)
        run = await adapter.submit(brief, **target)
        self.owners[run.run_id] = adapter
        return run

    async def events(self, run):
        adapter = self.owners[run.run_id]
        try:
            async for event in adapter.events(run):
                yield event
        finally:
            await adapter.close()
            self.owners.pop(run.run_id, None)

    async def interrupt(self, run):
        adapter = self.owners.get(run.run_id)
        return await adapter.interrupt(run) if adapter else False

    async def reply_decision(self, run, answer):
        adapter = self.owners.get(run.run_id)
        return await adapter.reply_decision(run, answer) if adapter else False

    async def close(self):
        for adapter in list(self.owners.values()):
            await adapter.close()

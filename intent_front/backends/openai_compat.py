import json
import re
import httpx

from .base import ManagedAdapter
from ..scope import atomic_json


class OpenAIAdapter(ManagedAdapter):
    async def execute(self, job):
        from ..llm import completion_url
        history_file = job.directory / ".agent-history.json"
        messages = json.loads(history_file.read_bytes()) if history_file.exists() else [
            {"role": "system", "content": "按简报直接返回完整成品正文。交付 HTML 时返回单文件 HTML。"}]
        messages.append({"role": "user", "content": job.brief.model_dump_json()})
        job.emit("progress", summary="已准备简报及修订历史")
        key = self.settings.backend_api_key.get_secret_value()
        async with httpx.AsyncClient() as client:
            response = await client.post(completion_url(self.settings.backend_base_url),
                headers={"Authorization": "Bearer " + key} if key else {},
                json={"model": self.settings.backend_model, "messages": messages},
                timeout=self.settings.backend_timeout)
            response.raise_for_status()
        body = response.json()["choices"][0]["message"]["content"]
        fenced = re.search(r"```html\s*\n(.*?)\n?```", body, re.S | re.I)
        html = fenced.group(1) if fenced else body
        if re.match(r"\s*(?:<!doctype\s+html|<html\b)", html, re.I):
            body = html
            (job.directory / f"v{job.ref.intent_version}.html").write_text(body, encoding="utf8")
        messages.append({"role": "assistant", "content": body})
        atomic_json(history_file, messages)
        job.deliver("模型已交付", body, local_files=False)

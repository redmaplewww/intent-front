import asyncio
from contextlib import AsyncExitStack
from ipaddress import IPv6Interface
from threading import Lock
import json
import os
import shutil
import importlib.util
from pathlib import Path
import sys
from urllib.parse import urlsplit

import httpx
from .config import environment


PROMPTS = {
    "scope_notes": "从授权资料摘出岗位、对象、交接规则、红线、正常与异常案例，忠实保留事实。",
    "scope_draft": "仅根据提供的材料生成待用户确认的工作范围档案，不添加临时偏好。",
    "lrv_step": (
        "你是前端意图助手。阅读工作范围、当前账本、消息、资料目录（含 matched_doc_excerpts 按需节选）和本轮 observations，"
        "按时间顺序共同处理 pending_user_messages 中全部未回复补充。优先利用 matched_doc_excerpts，仅在节选不足时才调用 read_more_doc。"
        "将新确认事实、受保护的要求和业务硬前提准确记进账本，合并或更新已有条款时优先用 replace_confirmed 按原 ID 替换，保留其余约束。"
        "confirmed 保持精炼（尽量控制在 10 条以内，主动合并同主题条款），从项目资料中识别到的硬红线记入 domain_rules 且不重复抄进 confirmed。"
        "对被否决的做法记 belief/reason，并按 ID 删除同义假设。"
        "只将临时例外记入本会话。只有用户明确长期改变业务规则时可提出 scope_proposal。"
        "用面向用户的两三句具体推演复述 R；仅对真正阻塞的偏好或未知规则提问。"
        "涉及业务规则要检查案例。核验通过后根据结果选出口。"
        "先讨论、审查方案、缺少关键事实或存在红线冲突仅回复人；低成本可逆试样派 draft，"
        "仅当用户明确要求动手实现/修改并已确认边界时才选 dispatch_execute。将派工目标写入 goal。后端在途时，查进度或讨论选 none，"
        "修改同一任务选 supersede，独立工作选 parallel。阻塞问题能据档案回答则 reply_backend_decision。"
    ),
    "v_case_check": "逐个用档案的所有案例、红线核对拟提交的账本、派工指令与复述。列出所有已查案例 ID、冲突和修正建议，客观安全才 passed。",
    "react": "你是异步协作前端助手，请理解用户实际任务并善用工具。每步选择一个工具，检查观察结果并推进任务。可在一轮内回复用户并派工。完成本轮后 finish。",
}


_proxy_env_lock = Lock()


def async_client(**kwargs):
    """Construct an HTTPX client, retrying its IPv6 NO_PROXY parsing bug."""
    with _proxy_env_lock:
        try:
            return httpx.AsyncClient(**kwargs)
        except httpx.InvalidURL:
            key = "no_proxy" if "no_proxy" in os.environ else "NO_PROXY"
            original = os.environ.get(key, "")
            entries = original.split(",")
            has_cidr = False
            for i, entry in enumerate(entries):
                host = entry.strip()
                if "/" not in host or ":" not in host:
                    continue
                try:
                    address = IPv6Interface(host)
                except ValueError:
                    continue
                has_cidr = True
                # Only a /128 can be replaced by a single host without narrowing the bypass.
                if address.network.prefixlen == 128:
                    entries[i] = str(address.ip)
            if not has_cidr or not kwargs.get("trust_env", True):
                raise
            try:
                os.environ[key] = ",".join(entries)
                return httpx.AsyncClient(**kwargs)
            except httpx.InvalidURL:
                return httpx.AsyncClient(**{**kwargs, "trust_env": False})
            finally:
                os.environ[key] = original


class ModelError(Exception):
    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.retryable = retryable


def inference_worker():
    """Run only inside the vault-injected child. Never return headers or URLs."""
    print("INTENT_VAULT_READY", flush=True)
    payload = json.load(sys.stdin.buffer)
    try:
        root = (
            os.environ["INTENT_VAULT_ENDPOINT"]
            .rstrip("/")
            .removesuffix("/chat/completions")
        )
        if urlsplit(root).scheme != "https":
            raise ValueError("endpoint")
        if not root.endswith("/v1"):
            root += "/v1"
        async def post():
            async with async_client(timeout=payload["timeout"]) as client:
                return await client.post(
                    root + "/chat/completions",
                    headers={"Authorization": "Bearer " + os.environ["INTENT_VAULT_KEY"]},
                    json=payload["request"],
                )

        response = asyncio.run(post())
        if response.is_error:
            result = {
                "error": f"模型服务 HTTP {response.status_code}",
                "retryable": response.status_code in (429, 502, 503, 504),
            }
        else:
            choice = response.json()["choices"][0]
            if choice.get("finish_reason") == "length":
                result = {"error": "模型输出截断", "retryable": True}
            else:
                result = {"content": choice["message"]["content"]}
    except httpx.TimeoutException:
        result = {"error": "模型请求超时", "retryable": True}
    except httpx.RequestError as exc:
        result = {"error": f"模型网络请求异常（{type(exc).__name__}）", "retryable": True}
    except (ValueError, TypeError, KeyError, IndexError):
        result = {"error": "模型端点或响应不可用", "retryable": False}
    sys.stdout.buffer.write(b"INTENT_RESPONSE " + json.dumps(result).encode() + b"\n")



def completion_url(base):
    base = base.rstrip("/")
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


class FrontModel:
    def __init__(self, store, *, transport=None):
        self.store = store
        self.vault_lock = asyncio.Lock()
        self.client = async_client(transport=transport)

    async def complete(self, messages, *, structured=False):
        settings = self.store.get()
        request = {"model": settings.llm_model, "messages": messages, "temperature": 0}
        if structured:
            request["response_format"] = {"type": "json_object"}
        key = settings.llm_api_key.get_secret_value()
        env = environment()
        vault_path = settings.llm_vault_cli or env.get("INTENT_VAULT_CLI") or env.get("FAMILIAR_TWIN_CLI") or ""
        vault = Path(vault_path) if vault_path else None
        if settings.llm_provider == "twin_vault" or (not key and vault and vault.is_file()):
            if not vault or not vault.is_file():
                raise ModelError("未配置凭据桥路径，请设置 INTENT_VAULT_CLI。")
            entry = settings.llm_vault_entry or env.get("INTENT_VAULT_ENTRY")
            if not entry:
                raise ModelError("请配置凭据条目名。")
            vault_python = env.get("INTENT_VAULT_PYTHON") or (
                sys.executable if importlib.util.find_spec("pykeepass")
                else shutil.which("python") or sys.executable
            )
            inject = [vault_python, str(vault), "inject", entry]
            args = [*inject, "--field", "url", "--env", "INTENT_VAULT_ENDPOINT", "--",
                    *inject, "--env", "INTENT_VAULT_KEY", "--", sys.executable, "-c",
                    "from intent_front.llm import inference_worker; inference_worker()"]
            from .backends.process import owned_process

            async def run_bridge(stack):
                async with self.vault_lock:
                    try:
                        proc = await stack.enter_async_context(owned_process(args, stdout=asyncio.subprocess.PIPE,
                            stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL))
                        proc.stdin.write(json.dumps({"request": request, "timeout": settings.llm_timeout}).encode())
                        await proc.stdin.drain()
                        proc.stdin.close()
                        # The injected worker has both credentials before it starts its network request.
                        while line := await proc.stdout.readline():
                            if line.startswith((b"INTENT_VAULT_READY", b"INTENT_RESPONSE ")):
                                break
                    except BaseException:
                        # Reap a cancelled bridge before the next caller opens the vault.
                        await stack.aclose()
                        raise
                output = line + await proc.stdout.read()
                await proc.wait()
                return proc, output

            async with AsyncExitStack() as stack:
                proc, output = await asyncio.wait_for(run_bridge(stack), settings.llm_timeout + 15)
                frame = next((line for line in output.splitlines() if line.startswith(b"INTENT_RESPONSE ")), None)
                if proc.returncode or not frame:
                    raise ModelError("凭据桥未就绪，请确认 twin 已解锁且条目可用。")
                result = json.loads(frame.split(b" ", 1)[1])
                if "error" in result:
                    raise ModelError(result["error"], result["retryable"])
                return result["content"]
        try:
            response = await self.client.post(completion_url(settings.llm_base_url), json=request,
                                              headers={"Authorization": "Bearer " + key} if key else {},
                                              timeout=settings.llm_timeout)
        except httpx.TimeoutException:
            raise ModelError("模型请求超时", retryable=True) from None
        except httpx.RequestError as exc:
            raise ModelError(f"模型网络请求异常（{type(exc).__name__}）", retryable=True) from None
        if response.is_error:
            raise ModelError(f"模型服务 HTTP {response.status_code}", response.status_code in (429, 502, 503, 504))
        return response.json()["choices"][0]["message"]["content"]

    async def infer(self, stage, context, schema):
        if self.store.get().llm_provider == "demo":
            if stage == "scope_notes":
                return {"summary": context["text"][:1000]}
            if stage == "scope_draft":
                return {"scope_id": context["scope_id"], "domain": context["title"], "role": "本地演示"}
            if stage == "v_case_check":
                return {"passed": True, "violations": [], "checked_case_ids": [c["id"] for c in context["scope"]["golden_cases"]]}
            text = " ".join(m["text"] for m in context["pending_user_messages"]) or context["trigger"]["text"]
            return {"thought_summary": "本地演示", "ledger_patch": {"goal": text[:500],
                    "add_confirmed": [text[:400]]}, "feynman_restate": "演示模式已记录：" + text[:400],
                    "next_action": "dispatch_draft", "backend_impact": "supersede"}
        prompt = PROMPTS[stage] + "\n返回符合以下结构的 JSON：" + json.dumps(schema.model_json_schema(), ensure_ascii=False)
        return await self.complete([{"role": "system", "content": prompt},
                                    {"role": "user", "content": json.dumps(context, ensure_ascii=False)}], structured=True)

    async def probe(self):
        if self.store.get().llm_provider == "demo":
            return {"ok": True, "detail": "本地演示，无网络调用"}
        reply = await self.complete([{"role": "user", "content": "Reply with OK"}])
        return {"ok": bool(reply), "detail": "模型已响应" if reply else "模型响应为空"}

    async def close(self):
        await self.client.aclose()

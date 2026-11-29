"""Adapter contracts, workspace ownership, bounded file delivery and run lifetime."""
import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
from typing import Literal, Protocol

from ..ledger import new_id
from ..models import BackendEvent, IntentBrief, RunRef, StrictModel
from ..scope import atomic_json, checked_id

def compile_brief(session, mode, delta, done_when):
    ledger = session.ledger
    brief = IntentBrief(
        session_id=session.session_id,
        intent_version=session.intent_version + 1,
        supersedes_version=session.intent_version or None,
        mode=mode,
        goal=ledger.goal,
        must_keep=[c.text for c in ledger.confirmed]
        + [r.rule for r in ledger.domain_rules],
        assumptions=[a.text for a in ledger.assumptions],
        do_not=[f"{r.belief}（原因：{r.reason}）" for r in ledger.rejected]
        + (session.scope.out_of_scope if session.scope else []),
        delta_from_prev=delta,
        done_when=done_when,
    )
    session.intent_version = brief.intent_version
    return brief


def receive_artifact(session, event):
    if event.intent_version < session.intent_version:
        session.historical_artifacts.append(event)
        return "artifact.historical"
    if event.intent_version == session.intent_version:
        session.current_artifact = event
        return "artifact.ready"
    raise ValueError("后端返回未知未来版本")


class BackendAdapter(Protocol):
    async def close(self): ...
    async def submit(self, brief: IntentBrief) -> RunRef: ...
    async def interrupt(self, run_ref: RunRef) -> bool: ...
    async def reply_decision(self, run_ref: RunRef, answer: str) -> bool: ...
    def events(self, run_ref: RunRef) -> AsyncIterator[BackendEvent]: ...


class ExecutorReply(StrictModel):
    kind: Literal["artifact_ready", "need_decision"]
    summary: str
    content: str
    question: str


_MAX_INLINE_BYTES = 512 * 1024
_ARTIFACT_PATH = re.compile(
    r"""["'«“「\x60]([^"'»”」\x60\r\n]+\.(?:html?|md|txt))["'»”」\x60]"""
    r"""|([^\s"'()\[\]<>,;，。；：“”「」\x60]+\.(?:html?|md|txt))\b""", re.I
)


def _read_artifact(root, path):
    try:
        relative = path.relative_to(root)
        if any(part.startswith(".") or ":" in part for part in relative.parts):
            return None
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or any(
            part.startswith(".") for part in resolved.relative_to(root).parts
        ):
            return None
        if not resolved.is_file() or resolved.stat().st_size > _MAX_INLINE_BYTES:
            return None
        with resolved.open("rb") as stream:
            data = stream.read(_MAX_INLINE_BYTES + 1)
        if len(data) <= _MAX_INLINE_BYTES:
            return data.decode("utf-8-sig")
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _resolve_artifact_content(directory: Path, reply: ExecutorReply, *, scan=True) -> str:
    text = reply.content.strip()
    if (reply.kind != "artifact_ready" or len(text) >= 256
            or re.match(r"^(?:<!doctype\s+html\b|<html\b)", text, re.I)):
        return reply.content

    root = directory.resolve()
    for source in (text, reply.summary):
        # The entire reply may be an unquoted path with spaces.
        names = [source.strip()] if source.strip().lower().endswith((".html", ".htm", ".md", ".txt")) else []
        names.extend(a or b for a, b in _ARTIFACT_PATH.findall(source))
        for name in names:
            body = _read_artifact(root, root / name)
            if body is not None:
                return body

    if not scan:
        return reply.content
    candidates = []
    for folder, dirs, files in os.walk(root):
        # Prune hidden trees, symlinks and Windows junctions before descent.
        for name in dirs.copy():
            child = Path(folder) / name
            try:
                keep = not name.startswith(".") and child.resolve() == child
            except (OSError, RuntimeError):
                keep = False
            if not keep:
                dirs.remove(name)
        for name in files:
            path = Path(folder) / name
            if name.startswith(".") or path.suffix.lower() not in {".html", ".htm"}:
                continue
            try:
                candidates.append((path.lstat().st_mtime_ns, path))
            except OSError:
                continue
    for _, path in sorted(candidates, reverse=True):
        body = _read_artifact(root, path)
        if body is not None:
            return body
    return reply.content



def resolve_executable(name, configured=""):
    candidate = configured or name
    found = shutil.which(candidate)
    if not found and Path(candidate).is_file():
        found = str(Path(candidate).resolve())
    if name == "codex" and os.name == "nt" and not configured:
        direct = shutil.which("codex.exe")
        if direct:
            return direct
        roots = []
        if appdata := os.environ.get("APPDATA"):
            roots.append(Path(appdata) / "npm")
        if shim := shutil.which("codex.cmd"):
            roots.append(Path(shim).parent)
        for root in roots:
            package = root / "node_modules/@openai/codex"
            for binary in sorted(package.rglob("codex.exe")):
                if binary.is_file():
                    return str(binary)
    return found


@dataclass
class Job:
    ref: RunRef
    brief: IntentBrief
    directory: Path
    queue: asyncio.Queue
    task: asyncio.Task | None = None

    target_workspace: Path | None = None
    target_host_session_id: str | None = None

    @property
    def cwd(self):
        return self.target_workspace or self.directory

    def emit(self, kind, **fields):
        self.queue.put_nowait(BackendEvent(run_id=self.ref.run_id,
                                          intent_version=self.ref.intent_version,
                                          kind=kind, **fields))

    def deliver(self, summary, content, *, local_files=True):
        reply = ExecutorReply(kind="artifact_ready", summary=summary, content=content, question="")
        body = _resolve_artifact_content(self.cwd, reply, scan=self.target_workspace is None) if local_files else content
        artifact = self.directory / ".familiar-artifacts" / f"v{self.ref.intent_version}.json"
        atomic_json(artifact, {"intent_version": self.ref.intent_version, "content": body})
        self.emit("artifact_ready", summary=summary, artifact_ref=str(artifact), artifact_content=body)


class ManagedAdapter:
    def __init__(self, settings, data_root):
        self.settings = settings
        self.root = Path(data_root) / "intent_front" / "backend"
        self.jobs = {}

    async def submit(self, brief, *, target_workspace=None, target_host_session_id=None):
        ref = RunRef(run_id=new_id(), intent_version=brief.intent_version)
        session = self.root / checked_id(brief.session_id)
        bindings = session / "_bindings"
        binding = bindings / f"v{brief.intent_version}.json"
        parent = bindings / f"v{brief.supersedes_version}.json"
        previous = binding if binding.is_file() else parent
        workspace = checked_id(json.loads(previous.read_bytes())) if previous.is_file() else ref.run_id
        directory = session / workspace
        # A revision may toggle project access. Keep its thread metadata isolated by context.
        if target_workspace or target_host_session_id:
            directory = directory / "host"
        directory.mkdir(exist_ok=True, parents=True)
        atomic_json(binding, workspace)
        job = Job(ref, brief, directory, asyncio.Queue(), target_workspace=target_workspace,
                  target_host_session_id=target_host_session_id)
        self.jobs[ref.run_id] = job
        job.task = asyncio.create_task(self._execute(job))
        return ref

    async def _execute(self, job):
        try:
            await asyncio.wait_for(self.execute(job), self.settings.backend_timeout)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            job.emit("failed", summary="后端执行超时")
        except Exception as exc:
            job.emit("failed", summary=f"后端调用失败（{type(exc).__name__}），请检查执行器配置与可用性。")
        finally:
            job.queue.put_nowait(None)

    async def events(self, run):
        job = self.jobs[run.run_id]
        try:
            while (event := await job.queue.get()) is not None:
                yield event
        finally:
            if job.task and not job.task.done():
                job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
            self.jobs.pop(run.run_id, None)

    async def interrupt(self, run):
        job = self.jobs.get(run.run_id)
        if not job or job.task.done():
            return False
        job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)
        job.queue.put_nowait(None)
        return True

    async def reply_decision(self, run, answer):
        return False

    async def close(self):
        for job in list(self.jobs.values()):
            await self.interrupt(job.ref)
        self.jobs.clear()

"""Discovery, identity and activity for parallel host sessions."""

import asyncio
from dataclasses import asdict, dataclass
from concurrent.futures import Future
from functools import lru_cache, wraps
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

from .scope import atomic_json
from .workspace import refresh_rules, scan_rule_files


@lru_cache(maxsize=8)
def _discover(roots, epoch):
    paths = {}
    ambiguous = set()
    for root in roots:
        base = Path(root).expanduser().resolve()
        parents = [base]
        for _ in range(2):
            children = []
            for parent in parents:
                try:
                    entries = list(parent.iterdir())
                except OSError:
                    continue
                for p in entries:
                    if p.name.startswith(".") or p.name in {
                        "node_modules",
                        "__pycache__",
                    }:
                        continue
                    try:
                        if p.resolve() != p or not p.is_dir():
                            continue
                    except (OSError, RuntimeError):
                        continue
                    if p.name in paths and paths[p.name] != str(p):
                        ambiguous.add(p.name)
                    paths[p.name] = str(p)
                    children.append(p)
            parents = children
    return {name: path for name, path in paths.items() if name not in ambiguous}


def discover_projects(project_roots):
    return _discover(tuple(project_roots), int(time.monotonic() // 10)).copy()


def match_window_to_project(process_name, title, project_index):
    process = Path(process_name or "").stem.casefold()
    label = (title or "").casefold()
    apps = {
        "antigravity": "antigravity",
        "claude": "claude_code",
        "codex": "codex",
        "zcode": "zcode",
        "visual studio code": "vscode",
        "code": "vscode",
        "terminal": "terminal",
        "powershell": "terminal",
        "pwsh": "terminal",
        "cmd": "terminal",
        "chrome": "browser",
        "msedge": "browser",
        "firefox": "browser",
    }
    app = next((v for k, v in apps.items() if k in process), "unknown")
    if app in {"unknown", "terminal", "browser"}:
        app = next((v for k, v in list(apps.items())[:5] if k in label), app)
    matches = sorted(
        (n for n in project_index if n.casefold() in label), key=len, reverse=True
    )
    path = (
        project_index[matches[0]]
        if matches and (len(matches) == 1 or len(matches[0]) > len(matches[1]))
        else None
    )
    return app, path


@dataclass
class HostSessionRef:
    binding_key: str
    host_app: str
    workspace_path: str
    project_name: str
    session_id: str
    host_session_id: str = ""
    session_title: str = ""
    target_hwnd: int | None = None
    target_title: str = ""
    last_active_at: float = 0
    attached: bool = False
    parent_binding_key: str = ""


def on_service_loop(method):
    """Marshal native-thread mutations to the same loop that owns service tasks and SSE queues."""

    @wraps(method)
    def invoke(self, *args, **kwargs):
        loop = self.loop
        if loop is None or threading.get_ident() == self.owner_thread:
            return method(self, *args, **kwargs)
        result = Future()

        def deliver():
            try:
                result.set_result(method(self, *args, **kwargs))
            except Exception as exc:
                result.set_exception(exc)

        loop.call_soon_threadsafe(deliver)
        return result.result(timeout=15)

    return invoke


def observation_time(value, fallback):
    from datetime import datetime, timezone
    from math import isfinite

    try:
        seconds = float(value)
        if isfinite(seconds):
            return seconds / 1000 if abs(seconds) >= 1e11 else seconds
    except (ValueError, TypeError):
        if isinstance(value, str):
            try:
                moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()
            except (ValueError, OverflowError, OSError):
                pass
    return fallback


class HostSessionRegistry:
    def __init__(self, directory, service, store):
        self.path = Path(directory) / "host_sessions.json"
        self.lock = threading.RLock()
        self.loop = self.owner_thread = None
        self.service = service
        self.store = store
        data = json.loads(self.path.read_text("utf8")) if self.path.exists() else {}
        self.refs = {
            r["binding_key"]: HostSessionRef(**r) for r in data.get("sessions", [])
        }
        # HWNDs are live observations. Never restore a paste target across process restarts.
        for ref in self.refs.values():
            ref.target_hwnd = None
            ref.attached = False
        self.active_binding_key = None
        self.pool_subscribers = set()
        self.stamps = {}
        self.watched_sessions = {}

    def start(self):
        self.loop = asyncio.get_running_loop()
        self.owner_thread = threading.get_ident()

    def save(self):
        atomic_json(
            self.path,
            {
                "active_binding_key": self.active_binding_key,
                "sessions": [asdict(r) for r in self.refs.values()],
            },
        )

    def describe(self, ref):
        s = self.service.session(ref.session_id)
        return dict(
            asdict(ref),
            lrv_busy=any(
                m.status == "received" and m.role != "assistant" for m in s.messages
            ),
            has_messages=bool(s.messages),
            backend_status=s.runs[-1].status if s.runs else "idle",
            intent_version=s.intent_version,
            is_foreground=ref.binding_key == self.active_binding_key,
            activity_seq=next(
                (
                    e.seq
                    for e in reversed(s.events)
                    if e.kind
                    in {"message.replied", "artifact.ready", "artifact.historical"}
                ),
                0,
            ),
        )

    def sessions(self):
        with self.lock:
            return sorted((self.describe(r) for r in self.refs.values()), key=lambda row: (
                row["is_foreground"],
                row["lrv_busy"] or row["backend_status"] in {"running", "waiting_decision"},
                row["has_messages"], row["host_app"] != "unknown", row["last_active_at"],
            ), reverse=True)

    def execution_target(self, sid, adapter):
        with self.lock:
            for ref in self.refs.values():
                if ref.session_id == sid:
                    directory = Path(ref.workspace_path) if ref.workspace_path else None
                    native = ref.host_app == adapter and not ref.parent_binding_key
                    return dict(target_workspace=directory if directory and directory.is_dir() else None,
                                target_host_session_id=ref.host_session_id if native else None)
        return {}

    def broadcast(self, kind, payload):
        # Registry mutations and service events are delivered on the owning ASGI loop.
        for queue in self.pool_subscribers:
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(("host.sessions", self.sessions()))
            else:
                queue.put_nowait((kind, payload))

    def activity(self, session, kind):
        with self.lock:
            ref = next(
                (r for r in self.refs.values() if r.session_id == session.session_id),
                None,
            )
            if not ref:
                return
            if kind == "message.received":
                ref.attached = True
            event = (
                "session.replied"
                if kind == "message.replied"
                else (
                    "session.artifact"
                    if kind.startswith("artifact.")
                    else "session.status"
                )
            )
            data = self.describe(ref)
            self.broadcast(event, data)
            if event != "session.status":
                self.broadcast("session.activity", data)

    @on_service_loop
    def report_focus(
        self,
        *,
        host_app="unknown",
        host_session_id=None,
        workspace_path=None,
        session_title="",
        target_hwnd=None,
        target_title="",
        window_title="",
        process_name="",
        source="heartbeat",
        observed_at: float | None = None,
        _rules=None,
    ):
        with self.lock:
            title = window_title or target_title or session_title
            if not workspace_path or host_app == "unknown":
                detected, matched = match_window_to_project(
                    process_name,
                    title,
                    {} if workspace_path else discover_projects(self.store.get().project_roots),
                )
                workspace_path = workspace_path or matched
                if host_app == "unknown":
                    host_app = detected
            if not workspace_path and not host_session_id:
                raise ValueError("窗口标题未匹配到唯一项目")
            root = (
                Path(workspace_path).expanduser().resolve(strict=True)
                if workspace_path
                else None
            )
            if root and not root.is_dir():
                raise ValueError("项目路径必须是目录")
            norm = os.path.normcase(str(root)) if root else ""
            key = (
                f"{host_app}:{host_session_id}"
                if host_session_id
                else f"{host_app}:{norm}"
            )
            if not host_session_id and target_hwnd:
                key += f":{target_hwnd}"
                # A plugin heartbeat identifies a native thread more precisely than a window.
                native = next(
                    (
                        r
                        for r in self.refs.values()
                        if r.target_hwnd == target_hwnd
                        and r.workspace_path == str(root)
                        and (r.host_app == host_app or source == "window")
                        and r.host_session_id
                        and not r.parent_binding_key
                    ),
                    None,
                )
                if native:
                    key = native.binding_key
            ref = self.refs.get(key)
            if ref is None and host_session_id and target_hwnd and root:
                # Promote an exact window observation when its plugin first supplies a thread ID.
                fallback = f"{host_app}:{norm}:{target_hwnd}"
                prior = self.refs.get(fallback)
                if (
                    prior
                    and prior.target_hwnd == target_hwnd
                    and not prior.host_session_id
                ):
                    ref = self.refs.pop(fallback)
                    ref.binding_key, ref.host_session_id = key, host_session_id
                    self.refs[key] = ref
                    for child in self.refs.values():
                        if child.parent_binding_key == fallback:
                            child.parent_binding_key = key
            created = ref is None
            if ref is None:
                session = self.service.create(
                    title=session_title or (root.name if root else host_app)
                )
                ref = HostSessionRef(
                    key,
                    host_app,
                    str(root or ""),
                    root.name if root else host_app,
                    session.session_id,
                    host_session_id or "",
                )
                self.refs[key] = ref
            if root:
                if ref.workspace_path and os.path.normcase(ref.workspace_path) != norm:
                    raise ValueError("宿主会话已属于另一个项目")
                ref.workspace_path, ref.project_name = str(root), root.name
                refresh_rules(
                    self.service,
                    self.service.session(ref.session_id),
                    scan_rule_files(root) if _rules is None else _rules,
                )
            if target_hwnd:
                for other in self.refs.values():
                    if (
                        other is not ref
                        and other.parent_binding_key != key
                        and other.target_hwnd == target_hwnd
                    ):
                        other.target_hwnd = None
                ref.target_hwnd = target_hwnd
                ref.target_title = title
            ref.session_title = session_title or ref.session_title
            ref.last_active_at = (max(ref.last_active_at, observed_at)
                                  if source == "watcher" and observed_at is not None else time.time())
            if source != "watcher":
                self.active_binding_key = key
            self.save()
            data = self.describe(ref)
            if created or source == "watcher":
                self.broadcast("host.sessions", self.sessions())
            if source != "watcher":
                self.broadcast("host.focused", data)
            return {"binding": data, "session_id": ref.session_id, "created": created}

    @on_service_loop
    def spawn_parallel(self, service, binding_key):
        with self.lock:
            ref = self.refs[binding_key]
            result = self.report_focus(
                host_app=ref.host_app,
                host_session_id=uuid4().hex,
                workspace_path=ref.workspace_path or None,
                session_title=(ref.project_name + " · 新任务"),
                target_title=ref.target_title,
            )
            # A manual branch is another intent task directed at the same external host.
            branch = self.refs[result["binding"]["binding_key"]]
            branch.parent_binding_key = ref.parent_binding_key or ref.binding_key
            branch.target_hwnd = ref.target_hwnd
            self.save()
            result["binding"] = self.describe(branch)
            self.broadcast("host.sessions", self.sessions())
            return result

    @on_service_loop
    def clear_focus(self):
        with self.lock:
            if self.active_binding_key is not None:
                self.active_binding_key = None
                self.save()
                self.broadcast("host.sessions", self.sessions())

    @on_service_loop
    def detach(self, key):
        with self.lock:
            self.refs[key].attached = False
            self.save()
            self.broadcast("host.sessions", self.sessions())

    def project_index(self):
        index = discover_projects(self.store.get().project_roots)
        with self.lock:
            for ref in self.refs.values():
                if ref.workspace_path:
                    index.setdefault(ref.project_name, ref.workspace_path)
        return index

    def target(self, key, sid):
        with self.lock:
            ref = (
                self.refs.get(key)
                if key
                else next((r for r in self.refs.values() if r.session_id == sid), None)
            )
            if not ref or (sid and ref.session_id != sid) or not ref.target_hwnd:
                return None
            return ref.target_hwnd, ref.project_name

    def scan_changes(self):
        projects = discover_projects(self.store.get().project_roots)
        signals = []
        for path in projects.values():
            root = Path(path)
            for name, app in (
                (".codex/collab_sessions.json", "codex"),
                (".agents/LIVE_PULSE.md", "unknown"),
            ):
                file = root / name
                try:
                    if not file.resolve().is_relative_to(root):
                        continue
                    stat = file.stat()
                    stamp = stat.st_mtime_ns
                    if self.stamps.get(file) == stamp:
                        continue
                    records = {}
                    if app == "codex":
                        with file.open("rb") as stream:
                            records = json.loads(stream.read(256 * 1024))
                        if not isinstance(records, dict):
                            continue
                    self.stamps[file] = stamp
                    if app == "codex":
                        for key, row in records.items():
                            if not isinstance(row, dict):
                                continue
                            marker = observation_time(row.get("updated_at"), stat.st_mtime)
                            if self.watched_sessions.get((file, key)) == marker:
                                continue
                            self.watched_sessions[file, key] = marker
                            signals.append(
                                dict(
                                    host_app=app,
                                    workspace_path=path,
                                    observed_at=marker,
                                    host_session_id=row.get("thread_id") or key,
                                )
                            )
                    else:
                        signals.append(dict(host_app=app, workspace_path=path, observed_at=stat.st_mtime))
                except (ValueError, OSError, RuntimeError):
                    continue
        return signals

    async def watch(self):
        while True:
            for signal in await asyncio.to_thread(self.scan_changes):
                try:
                    rules = await asyncio.to_thread(scan_rule_files, Path(signal["workspace_path"]))
                    self.report_focus(**signal, source="watcher", _rules=rules)
                except (OSError, ValueError):
                    continue
            await asyncio.sleep(3)

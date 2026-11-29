import asyncio
from contextlib import AsyncExitStack
import json
import socket
from unittest.mock import Mock

from fastapi.testclient import TestClient
from intent_front.llm import async_client
import pytest
import uvicorn

from intent_front.config import SettingsStore
from intent_front.host_sessions import discover_projects, match_window_to_project
from intent_front.server import create_app
from intent_front.win32_sidecar import Windows, placed_bounds

API = "/v1/intent-front"


def projects(tmp_path):
    parent = tmp_path / "projects"
    parent.mkdir()
    for name in ("ProjectA", "ProjectB"):
        root = parent / name
        root.mkdir()
        (root / "README.md").write_text(name + " rules", encoding="utf8")
    return parent


def focus_payload(project, hwnd):
    return {
        "process_name": "Code.exe",
        "window_title": f"README.md - {project} - Visual Studio Code",
        "target_hwnd": hwnd,
        "source": "window",
    }


def test_discovery_identity_anchors_and_recovery(tmp_path, monkeypatch):
    parent = projects(tmp_path)
    for relative in (
        "ProjectA/ProjectAB",
        "ProjectA/ProjectAB/too-deep",
        ".hidden",
        "node_modules",
        "ProjectB/.venv",
    ):
        (parent / relative).mkdir()
    for value in (json.dumps([str(parent)]), str(parent) + ";", str(parent) + ","):
        monkeypatch.setenv("INTENT_PROJECT_ROOTS", value)
        assert SettingsStore(tmp_path).get().project_roots == [str(parent)]
    index = discover_projects([str(parent)])
    assert set(index) == {"ProjectA", "ProjectB", "ProjectAB"}
    assert match_window_to_project("Code.exe", "file - ProjectAB", index) == (
        "vscode",
        str(parent / "ProjectA/ProjectAB"),
    )
    app = create_app(tmp_path / "state")
    with TestClient(app) as cli:

        def focus(project, hwnd):
            resp = cli.post(API + "/host/focus", json=focus_payload(project, hwnd))
            assert resp.status_code == 200, resp.text
            return resp.json()

        a, b, other = (
            focus("ProjectA", 1001),
            focus("ProjectB", 2002),
            focus("ProjectA", 1002),
        )
        assert len({v["session_id"] for v in [a, b, other]}) == 3
        for result in (a, b, other):
            ref = result["binding"]
            snap = cli.get(API + "/sessions/" + ref["session_id"]).json()
            assert [d["text"] for d in snap["docs"]] == [ref["project_name"] + " rules"]
        assert focus("ProjectA", 1001)["created"] is False
        refs = cli.get(API + "/host/sessions").json()
        assert [r["session_id"] for r in refs if r["is_foreground"]] == [
            a["session_id"]
        ]
        # Real title matching, mocked OS handles and final keyboard operation.
        native = Windows.__new__(Windows)
        native.user = Mock()
        native.external = lambda hwnd: True
        titles = {1001: "file - ProjectA", 2002: "file - ProjectB"}
        native.title = lambda hwnd: titles[hwnd]
        native.project_index = lambda: index
        native.paste = Mock(return_value=True)
        app.state.desktop_inject = lambda text, hwnd, name: native.paste_anchored(
            hwnd, name
        )
        body = dict(
            binding_key=a["binding"]["binding_key"],
            session_id=a["session_id"],
            text="brief",
        )
        inject = lambda payload: cli.post(API + "/desktop/inject", json=payload).json()[
            "mode"
        ]
        assert inject(body) == "pasted"
        assert native.paste.call_args.args[0] == 1001
        titles[1001] = "file - ProjectAB"
        assert inject(body) == "clipboard_fallback"
        assert inject(dict(body, session_id=b["session_id"])) == "clipboard_fallback"
        assert native.paste.call_count == 1
        key = a["binding"]["binding_key"]
        branch = cli.post(API + "/host/sessions/" + key + "/spawn").json()["binding"]
        assert branch["session_id"] != a["session_id"] and branch["target_hwnd"] == 1001
        assert cli.post(API + "/host/sessions/" + key + "/detach").status_code == 200
    app = create_app(tmp_path / "state")
    with TestClient(app) as cli:
        ref = cli.get(API + "/host/sessions").json()[0]
        assert ref["target_hwnd"] is None
        assert (
            cli.post(API + "/host/focus", json=focus_payload("ProjectA", 1001)).json()[
                "session_id"
            ]
            == a["session_id"]
        )


@pytest.mark.parametrize("dpi", [96, 120, 144, 192])
def test_dpi_clamp(dpi):
    area = (40, 64, 2560, 1360)
    for opened in (True, False):
        x, y, w, h = placed_bounds(area, dpi, opened)
        scale = dpi / 96
        assert area[0] <= x * scale < (x + w) * scale <= area[2]
        assert area[1] <= y * scale < (y + h) * scale <= area[3]
        assert abs(area[2] - (x + w + 16) * scale) <= scale


def test_concurrent_multiturn_http_and_pool_broadcast(tmp_path):
    async def scenario():
        parent = projects(tmp_path)
        app = create_app(tmp_path / "state")
        svc = app.state.service
        svc.llm.store.update(
            {
                "project_roots": [str(parent)],
                "llm_provider": "demo",
                "backend_adapter": "mock",
            }
        )
        original = svc.llm.infer
        gates = {}

        async def infer(stage, context, schema):
            if stage == "lrv_step":
                name, turn = context["trigger"]["text"].split()
                arrivals, gate = gates.setdefault(turn, (set(), asyncio.Event()))
                arrivals.add(name)
                if len(arrivals) == 2:
                    gate.set()
                await asyncio.wait_for(gate.wait(), 4)
                await asyncio.sleep(0.03 if name == "ProjectA" else 0.005)
            return await original(stage, context, schema)

        svc.llm.infer = infer
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=1)
        )
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(0.01)
            async with (
                async_client(
                    base_url=f"http://127.0.0.1:{port}" + API, timeout=8
                ) as cli,
                AsyncExitStack() as stack,
            ):
                names = ["ProjectA", "ProjectB"]
                ids = []
                for i, name in enumerate(names):
                    result = await cli.post(
                        "host/focus", json=focus_payload(name, 1001 + i)
                    )
                    ids.append(result.json()["session_id"])
                readers = []
                for _ in range(2):
                    response = await stack.enter_async_context(
                        cli.stream("GET", "host/events")
                    )
                    readers.append(response.aiter_lines())

                async def consume(lines):
                    counts = {}
                    async for line in lines:
                        if line.startswith("event: "):
                            event = line[7:]
                        if line.startswith("data: ") and event in {
                            "session.status",
                            "session.replied",
                            "session.artifact",
                        }:
                            sid = json.loads(line[6:])["session_id"]
                            counts[sid, event] = counts.get((sid, event), 0) + 1
                            if all(
                                counts.get((s, "session.artifact"), 0) >= 2 for s in ids
                            ):
                                return counts

                listeners = [asyncio.create_task(consume(lines)) for lines in readers]
                try:
                    for number, turn in enumerate(("draft", "revise"), 1):
                        replies = await asyncio.gather(
                            *(
                                cli.post(
                                    f"sessions/{sid}/messages",
                                    json={
                                        "client_msg_id": turn,
                                        "text": name + " " + turn,
                                    },
                                )
                                for name, sid in zip(names, ids)
                            )
                        )
                        assert all(r.status_code == 202 for r in replies)
                        for sid in ids:
                            for _ in range(200):
                                snap = (await cli.get("sessions/" + sid)).json()
                                if (
                                    len(snap["runs"]) == number
                                    and snap["runs"][-1]["status"] == "completed"
                                ):
                                    break
                                await asyncio.sleep(0.025)
                            else:
                                pytest.fail("两轮没有独立完成")
                    results = await asyncio.wait_for(asyncio.gather(*listeners), 5)
                    for counts in results:
                        for sid in ids:
                            assert (
                                counts[sid, "session.replied"]
                                == counts[sid, "session.artifact"]
                                == 2
                            )
                            assert counts[sid, "session.status"] >= 2
                    for i, sid in enumerate(ids):
                        persisted = json.loads(
                            (svc.directory / (sid + ".json")).read_text("utf8")
                        )
                        assert len(persisted["briefs"]) == 2
                        for field in ("ledger", "messages", "briefs", "docs"):
                            data = json.dumps(persisted[field])
                            assert names[i] in data and names[1 - i] not in data
                finally:
                    for listener in listeners:
                        listener.cancel()
                    await asyncio.gather(*listeners, return_exceptions=True)
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 5)
            sock.close()

    asyncio.run(scenario())


def test_native_thread_reporting_and_watcher(tmp_path):
    parent = projects(tmp_path)
    app = create_app(tmp_path / "data")
    reg = app.state.hosts
    reg.store.update({"project_roots": [str(parent)]})
    marker = parent / "ProjectA" / ".codex" / "collab_sessions.json"
    marker.parent.mkdir()
    marker.write_text(json.dumps({"task": {"thread_id": "native-a", "updated_at": 1}}))
    changes = reg.scan_changes()
    assert changes == [
        {
            "host_app": "codex",
            "workspace_path": str(parent / "ProjectA"),
            "host_session_id": "native-a",
            "observed_at": 1.0,
        }
    ]
    assert reg.scan_changes() == []
    (parent / "ProjectB" / ".agents").mkdir()
    (parent / "ProjectB" / ".agents" / "LIVE_PULSE.md").write_text("project heartbeat")
    assert reg.scan_changes() == [
        {"host_app": "unknown", "workspace_path": str(parent / "ProjectB"),
         "observed_at": (parent / "ProjectB/.agents/LIVE_PULSE.md").stat().st_mtime}
    ]
    with TestClient(app):
        # Simulate a native listener arriving on a thread other than the FastAPI loop.
        window = reg.report_focus(
            host_app="codex", workspace_path=str(parent / "ProjectA"), target_hwnd=99
        )
        native = reg.report_focus(**changes[0], target_hwnd=99)
        assert window["session_id"] == native["session_id"]
        assert native["binding"]["binding_key"] == "codex:native-a"
        parallel = reg.report_focus(
            host_app="codex",
            host_session_id="native-b",
            workspace_path=str(parent / "ProjectA"),
            target_hwnd=99,
        )
        assert parallel["session_id"] != native["session_id"]
        assert reg.target("codex:native-a", native["session_id"]) is None


def test_vault_serializes_reads_but_overlaps_model_waits(tmp_path, monkeypatch):
    from intent_front.llm import FrontModel

    bridge = tmp_path / "bridge.py"
    bridge.write_text(
        """import json,sys,time
from pathlib import Path
request = json.load(sys.stdin)["request"]
name = request["messages"][0]["content"]
guard = Path("vault-reading")
guard.mkdir()
time.sleep(.05)
guard.rmdir()
print("INTENT_VAULT_READY", flush=True)
Path(name).touch()
deadline = time.monotonic()+4
while not (Path("first").exists() and Path("second").exists()):
    if time.monotonic()>deadline:
        sys.exit(1)
    time.sleep(.02)
print('INTENT_RESPONSE '+json.dumps({'content':name}))
""",
        encoding="utf8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("INTENT_VAULT_CLI", str(bridge))

    async def scenario():
        store = SettingsStore(tmp_path)
        store.update({"llm_provider": "twin_vault", "llm_vault_entry": "fixture"})
        model = FrontModel(store)
        try:
            replies = await asyncio.gather(
                *(
                    model.complete([{"role": "user", "content": name}])
                    for name in ("first", "second")
                )
            )
            assert replies == ["first", "second"]
        finally:
            await model.close()

    asyncio.run(scenario())


def test_watcher_observed_time_and_task_priority(tmp_path):
    app = create_app(tmp_path / "data")
    reg = app.state.hosts
    parent = projects(tmp_path)
    reg.store.update({"project_roots": [str(parent)]})
    marker = parent / "ProjectA/.codex/collab_sessions.json"
    marker.parent.mkdir()
    marker.write_text(json.dumps({"sec":{"updated_at":1700000000},
                                 "ms":{"updated_at":1700000000123},
                                 "iso":{"updated_at":"2023-11-14T22:13:21Z"},
                                 "invalid":{"updated_at":"unknown"}}))
    pulse = parent / "ProjectB/.agents/LIVE_PULSE.md"
    pulse.parent.mkdir()
    pulse.touch()
    for row in reg.scan_changes():
        reg.report_focus(**row, source="watcher")
    rows = reg.sessions()
    times = {r["host_session_id"]: r["last_active_at"] for r in rows}
    assert times == {"sec":1700000000, "ms":1700000000.123, "iso":1700000001,
                     "invalid":marker.stat().st_mtime, "":pulse.stat().st_mtime}
    assert rows[-1]["host_app"] == "unknown"
    sid = rows[-1]["session_id"]
    from intent_front.models import Message
    reg.service.session(sid).messages.append(Message(role="user", text="discussion", status="replied", msg_id="sample"))
    assert reg.sessions()[0]["session_id"] == sid
    focused = reg.report_focus(host_app="codex", host_session_id="sec")
    reg.report_focus(host_app="codex", host_session_id="sec", observed_at=1, source="watcher")
    assert reg.sessions()[0]["last_active_at"] == focused["binding"]["last_active_at"]

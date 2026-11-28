import os
import ctypes as C
from unittest.mock import Mock
import subprocess

from fastapi.testclient import TestClient

from intent_front.models import BackendEvent, IntentBrief
from intent_front.server import create_app
from intent_front.workspace import scan_rule_files


def test_allowlist_size_and_external_links(tmp_path):
    root = tmp_path / "project"
    (root / ".agents/rules").mkdir(parents=True)
    allowed = ["AGENTS.md", "README.md", ".agents/guide.md", ".agents/rules/check.md", ".cursorrules"]
    for name in allowed + ["code.py", "feature.ts", ".agents/tools.js"]:
        (root / name).write_text(name, encoding="utf8")
    assert set(scan_rule_files(root)) == set(allowed)
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "hidden.md").write_text("outside")
    target = tmp_path / "other"
    target.mkdir()
    link = target / ".agents"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True)
    assert scan_rule_files(target) == {}
    (root / "AGENTS.md").write_bytes(b"x" * 70000)
    assert scan_rule_files(root) == {"AGENTS.md": "x" * 65536}


def test_project_switch_refresh_and_restart(tmp_path):
    base = "/v1/intent-front"
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir()
    b.mkdir()
    rule = a / "AGENTS.md"
    rule.write_text("first")
    data = tmp_path / "state"
    with TestClient(create_app(data)) as client:
        def bind(root, new=False):
            res = client.post(base + "/workspaces/bind", json={"path": str(root), "new_session": new})
            assert res.status_code == 200
            return res.json()

        first = bind(a)
        sid = first["session_id"]
        assert not first["restored"] and first["rule_files"] == ["AGENTS.md"]
        client.post(base + f"/sessions/{sid}/docs", json={"title":"AGENTS.md","text":"manual"})
        assert bind(b)["session_id"] != sid
        rule.write_text("updated")
        assert bind(a)["restored"]
        docs = client.get(base + f"/sessions/{sid}").json()["docs"]
        assert sorted(d["text"] for d in docs) == ["manual", "updated"]
        fresh = bind(a, True)
        assert not fresh["restored"] and fresh["session_id"] != sid
        assert len(client.get(base + "/workspaces").json()) == 2
    with TestClient(create_app(data)) as client:
        again = client.post(base + "/workspaces/bind", json={"path": str(a)}).json()
        assert again["restored"] and again["session_id"] == fresh["session_id"]
        assert client.post(base + "/workspaces/bind", json={"path":str(a/"missing")}).status_code == 422


def test_export_preview_and_inject(tmp_path):
    app = create_app(tmp_path, token="test-token")
    with TestClient(app) as client:
        for mode in ["capsule","sidecar"]:
            res = client.get("/?mode=" + mode)
            assert res.status_code == 200 and "frame-ancestors 'none'" in res.headers["Content-Security-Policy"]
        base = "/v1/intent-front"
        assert client.post(base + "/desktop/inject",json={"text":"x"}).status_code == 401
        client.headers["X-Intent-Token"] = "test-token"
        sid = client.post(base + "/sessions", json={}).json()["session_id"]
        s = app.state.service.session(sid)
        path = base + "/sessions/" + sid
        s.ledger.goal = "prepare handover"
        result = client.get(path + "/brief/export").json()
        assert result["source"] == "ledger" and s.ledger.goal in result["markdown"]
        s.briefs.append(IntentBrief(session_id=sid, intent_version=1, mode="draft", goal="draft the page", do_not=["publish"]))
        result = client.get(path + "/brief/export").json()
        assert result["source"] == "brief" and result["intent_version"] == 1
        assert "draft the page" in result["markdown"] and "- publish" in result["markdown"]
        for v, content in [(1,"previous"), (2,"<html><script>test()</script></html>")]:
            artifact = BackendEvent(run_id=str(v), intent_version=v, kind="artifact_ready", artifact_content=content)
            if v == 1:
                s.historical_artifacts.append(artifact)
            else:
                s.current_artifact = artifact
        preview = client.get(path + "/artifacts/2/preview")
        assert preview.status_code == 200 and "sandbox" in preview.headers["Content-Security-Policy"]
        assert "&lt;script&gt;" in preview.text and "<script>" not in preview.text
        assert client.get(path + "/artifacts/1/preview").text == "previous"
        assert client.get(path + "/artifacts/3/preview").status_code == 404
        endpoint = base + "/desktop/inject"
        assert client.post(endpoint,json={"text":"hello"}).json()["mode"] == "clipboard_fallback"
        captured = []
        def paste(text):
            captured.append(text)
            return True
        app.state.desktop_inject = paste
        assert client.post(endpoint,json={"text":"hello"}).json()["mode"] == "pasted"
        assert captured == ["hello"]

        app.state.desktop_window_token = "unit-test-window"
        assert client.post(endpoint,json={"text":"web"}).json()["mode"] == "clipboard_fallback"
        client.headers["X-Sidecar-Window"] = "unit-test-window"
        assert client.post(endpoint,json={"text":"desktop"}).json()["mode"] == "pasted"
        assert captured == ["hello", "desktop"]


def test_paste_requires_matching_focus_and_only_sends_control_v(monkeypatch):
    from intent_front.win32_sidecar import Input, Windows
    native = Windows.__new__(Windows)
    native.user = Mock()
    native.user.IsWindow.return_value = True
    native.external = lambda hwnd: True
    native.user.GetForegroundWindow.return_value = 11
    monkeypatch.setattr("intent_front.win32_sidecar.time.sleep", lambda delay: None)
    assert not native.paste(22)
    native.user.SendInput.assert_not_called()
    native.user.GetForegroundWindow.return_value = 22
    native.user.SendInput.return_value = 4
    assert native.paste(22)
    count, inputs, size = native.user.SendInput.call_args.args
    assert count == 4 and size == C.sizeof(Input)
    assert [(i.data.key.vk, i.data.key.flags) for i in inputs] == [(17, 0), (86, 0), (86, 2), (17, 2)]

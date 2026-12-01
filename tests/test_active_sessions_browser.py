"""Optional real-browser regression for drafts, background unread and focus-follow."""

import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import httpx
import pytest


def test_parallel_task_switches_in_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    sync_playwright, expect = playwright.sync_playwright, playwright.expect
    with tempfile.TemporaryDirectory() as temp, socket.socket() as sock:
        base = Path(temp) / "projects"
        for name in ["ProjectA", "ProjectB"]:
            (base / name).mkdir(parents=True)
        (base / "ProjectB" / "AGENTS.md").write_text("project rules")
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        url = f"http://127.0.0.1:{port}"
        package_root = str(Path(__file__).resolve().parents[1])
        pythonpath = os.environ.get("PYTHONPATH", "")
        env = dict(
            os.environ,
            PYTHONPATH=package_root + (os.pathsep + pythonpath if pythonpath else ""),
            INTENT_LLM_PROVIDER="demo",
            INTENT_BACKEND_ADAPTER="mock",
            INTENT_PROJECT_ROOTS=str(base),
            NO_PROXY="localhost,127.0.0.1",
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "intent_front",
                "--port",
                str(port),
                "--data-dir",
                temp,
            ],
            cwd=temp,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            with (
                httpx.Client(
                    base_url=url + "/v1/intent-front/", trust_env=False
                ) as api,
                sync_playwright() as pw,
            ):
                for _ in range(120):
                    try:
                        api.get("settings").raise_for_status()
                        break
                    except httpx.ConnectError:
                        time.sleep(0.1)

                def focus(name, hwnd):
                    result = api.post(
                        "host/focus",
                        json={
                            "window_title": name + " - Antigravity",
                            "process_name": "antigravity",
                            "target_hwnd": hwnd,
                        },
                    )
                    result.raise_for_status()
                    return result.json()["session_id"]

                a = focus("ProjectA", 1001)
                try:
                    browser = pw.chromium.launch(
                        channel="msedge" if sys.platform == "win32" else None,
                        headless=True,
                    )
                except playwright.Error as exc:
                    if "not found" in str(exc) or "doesn't exist" in str(exc):
                        pytest.skip("未安装浏览器测试引擎")
                    raise
                p = browser.new_page(viewport={"width": 430, "height": 700})
                errors = []
                p.on("pageerror", lambda error: errors.append(str(error)))
                p.goto(url + "/?mode=sidecar", wait_until="domcontentloaded")
                expect(p.locator("#project-name")).to_have_text("ProjectA")
                input = p.get_by_label("输入消息")
                input.fill("Draft for A")
                b = focus("ProjectB", 2002)
                pill = lambda name: p.locator("#host-pool button").filter(has_text=name)
                expect(pill("ProjectB")).to_be_visible()
                expect(p.locator("#project-name")).to_have_text("ProjectA")
                p.locator("button[data-tab=brief]").click()
                pill("ProjectB").click()
                expect(p.locator("#project-name")).to_have_text("ProjectB")
                expect(input).to_have_value("")
                input.fill("Draft for B")
                api.post(
                    f"sessions/{a}/messages",
                    json={"client_msg_id": "external", "text": "A brief"},
                )
                expect(pill("ProjectA")).to_contain_text("有新回复")
                pill("ProjectA").click()
                expect(p.locator("#project-name")).to_have_text("ProjectA")
                expect(p.locator("#side-brief")).to_be_visible()
                p.locator("button[data-tab=chat]").click()
                expect(input).to_have_value("Draft for A")
                expect(pill("ProjectA")).not_to_contain_text("有新回复")
                p.locator("#pin").click()
                expect(p.locator("#project-name")).to_have_text("ProjectB")
                expect(input).to_have_value("Draft for B")
                expect(p.locator("#scope-name")).to_contain_text("已自动加载 1 份项目规则（AGENTS.md）")
                for i in range(4):
                    api.post("host/focus", json={"host_app":"unknown", "host_session_id":f"old-{i}",
                            "session_title":f"Archive {i}", "source":"watcher"}).raise_for_status()
                more = p.get_by_label("更多会话")
                expect(more.locator("option").first).to_have_text("更多 (3)")
                expect(p.locator("#host-pool button")).to_have_count(3)
                expect(p.locator("#host-pool button").first).to_contain_text("ProjectB")
                expect(p.locator("#host-pool")).not_to_contain_text("unknown")
                expect(p.locator("#host-pool")).not_to_contain_text("空闲")
                assert p.locator("#host-pool").evaluate("el => el.scrollWidth <= el.clientWidth")
                label = more.locator("option").last.inner_text()
                more.select_option(label=label)
                expect(p.locator("#host-pool button").first).to_have_text(label)
                requests = []
                p.on("request", lambda r: requests.append((r.method,r.url)) if "/settings" in r.url else None)
                p.locator("#side-settings").click()
                p.locator("[name=llm_provider]").select_option("twin_vault")
                expect(p.locator("[name=llm_vault_cli]")).to_be_visible()
                expect(p.locator("[name=llm_vault_entry]")).to_be_visible()
                p.locator("[name=llm_provider]").select_option("demo")
                for action in ("llm", "backend"):
                    requests.clear()
                    with p.expect_response(lambda r: r.url.endswith("/settings/test-" + action)):
                        p.locator(f"#settings-form button[value={action}]").click()
                    assert requests == [("PUT",url+"/v1/intent-front/settings"),
                                        ("POST",url+"/v1/intent-front/settings/test-"+action)]
                assert not errors, errors
                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=10)

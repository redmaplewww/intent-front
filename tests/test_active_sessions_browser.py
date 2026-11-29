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
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        url = f"http://127.0.0.1:{port}"
        env = dict(
            os.environ,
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
            cwd=Path(__file__).resolve().parents[1],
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
                assert not errors, errors
                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=10)

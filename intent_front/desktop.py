"""Optional desktop shell. FastAPI and local web assets are shared with browser mode."""
import os
import socket
import threading
import time
from urllib.parse import urlsplit
import webbrowser

import uvicorn


class Shell:
    def __init__(self, webview, native, origin):
        self._webview = webview
        self._native = native
        self._origin = origin
        self._open = False
        self._lock = threading.RLock()

    def _set(self, opened):
        with self._lock:
            if opened:
                self._native.remember()
            screen = self._webview.screens[0]
            width, height = (min(430, screen.width), int(screen.height * .82)) if opened else (184, 46)
            self._window.resize(width, height)
            self._window.move(screen.x + screen.width - width, screen.y + (screen.height - height) // 2)
            self._open = opened
            mode = "sidecar" if opened else "capsule"
            self._window.evaluate_js(f"window.switchSidecarMode('{mode}')")

    def toggle_drawer(self):
        self._set(not self._open)

    def collapse(self):
        self._set(False)

    def pick_folder(self):
        result = self._window.create_file_dialog(self._webview.FOLDER_DIALOG)
        return result[0] if result else None

    def open_in_browser(self, url):
        target = urlsplit(url)
        if (target.scheme + "://" + target.netloc == self._origin and target.path == "/"
                and target.query.startswith("mode=preview&")):
            return webbrowser.open(url)
        return False

    def inject_text(self, text):
        with self._lock:
            if not self._open or not text or len(text) > 512 * 1024:
                return False
            if self._native.external(self._native.user.GetForegroundWindow()):
                return False
            previous = self._native.previous
            if not self._native.clipboard(text):
                return False
            self.collapse()
            if self._native.paste(previous):
                return True
            self._set(True)
            return False

    def quit(self):
        self._window.destroy()


def launch(app, port):
    try:
        import webview
    except ImportError:
        webview = None
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        sock.listen()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        native = listener = None
        try:
            while not server.started:
                if not thread.is_alive():
                    raise RuntimeError("本地服务启动失败")
                time.sleep(.03)
            if os.name != "nt" or not webview:
                print('浏览器副驾：' + origin + '/?mode=sidecar。Windows 桌面壳安装：pip install ".[desktop]"', flush=True)
                webbrowser.open(origin + "/?mode=sidecar")
                while thread.is_alive():
                    thread.join(.5)
                return
            from .win32_sidecar import Windows
            native = Windows()
            shell = Shell(webview, native, origin)
            screen = webview.screens[0]
            shell._window = webview.create_window("意图副驾", origin + "/?mode=capsule", js_api=shell,
                width=184, height=46, min_size=(150, 40), x=screen.x + screen.width - 184,
                y=screen.y + (screen.height - 46) // 2, frameless=True, easy_drag=False, on_top=True)
            app.state.desktop_window_token = webview.token
            app.state.desktop_inject = shell.inject_text
            listener = threading.Thread(target=native.listen, args=(shell.toggle_drawer,), daemon=True)
            webview.start(listener.start, gui="edgechromium")
        except KeyboardInterrupt:
            pass
        finally:
            if native:
                native.closed.set()
            app.state.desktop_inject = None
            server.should_exit = True
            thread.join(5)
            if listener and listener.is_alive():
                listener.join(1)


def main():
    from .server import main as serve
    serve(desktop=True)

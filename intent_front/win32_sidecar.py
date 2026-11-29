"""Windows focus tracking, global hotkey and Unicode clipboard paste."""
import ctypes as C
from ctypes import wintypes as W
import os
import threading
import time
from pathlib import Path
from .host_sessions import match_window_to_project

P = C.c_void_p


class Key(C.Structure):
    _fields_ = [("vk", W.WORD), ("scan", W.WORD), ("flags", W.DWORD),
                ("time", W.DWORD), ("extra", C.c_size_t)]


class Mouse(C.Structure):
    _fields_ = [("dx", W.LONG), ("dy", W.LONG), ("data", W.DWORD), ("flags", W.DWORD),
                ("time", W.DWORD), ("extra", C.c_size_t)]


class InputData(C.Union):
    _fields_ = [("key", Key), ("mouse", Mouse)]


class Input(C.Structure):
    _fields_ = [("type", W.DWORD), ("data", InputData)]


def placed_bounds(area, dpi, opened):
    # WinForms expects logical pixels. SPI is queried under a DPI-aware thread.
    scale = dpi / 96
    left, top, right, bottom = (round(edge / scale) for edge in area)
    width = min(430 if opened else 184, right - left)
    height = min(int((bottom-top)*.82) if opened else 46, bottom-top)
    return max(left, right-width-16), top+(bottom-top-height)//2, width, height


class Windows:
    def __init__(self):
        self.user = C.WinDLL("user32", use_last_error=True)
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        for lib, name, result, args in [
            (self.user, "GetWindowTextW", C.c_int, [P, W.LPWSTR, C.c_int]),
            (self.kernel, "OpenProcess", P, [W.DWORD,W.BOOL,W.DWORD]),
            (self.kernel, "CloseHandle", W.BOOL, [P]),
            (self.kernel, "QueryFullProcessImageNameW", W.BOOL, [P,W.DWORD,W.LPWSTR,C.POINTER(W.DWORD)]),
            (self.user, "GetForegroundWindow", P, []),
            (self.user, "GetWindowThreadProcessId", W.DWORD, [P, C.POINTER(W.DWORD)]),
            (self.user, "SetForegroundWindow", W.BOOL, [P]),
            (self.user, "IsWindow", W.BOOL, [P]),
            (self.user, "SetClipboardData", P, [W.UINT, P]),
            (self.user, "OpenClipboard", W.BOOL, [P]),
            (self.user, "SendInput", W.UINT, [W.UINT, C.POINTER(Input), C.c_int]),
            (self.kernel, "GlobalAlloc", P, [W.UINT, C.c_size_t]),
            (self.kernel, "GlobalLock", P, [P]),
            (self.kernel, "GlobalUnlock", W.BOOL, [P]),
            (self.kernel, "GlobalFree", P, [P]),
        ]:
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = result, args
        self.previous = None
        self.closed = threading.Event()
        self.remember()

    def get_work_area(self):
        change = getattr(self.user, "SetThreadDpiAwarenessContext", None)
        if change:
            change.argtypes, change.restype = [P], P
        old = change(P(-4)) if change else None
        try:
            rect = W.RECT()
            if not self.user.SystemParametersInfoW(0x30, 0, C.byref(rect), 0):
                raise C.WinError()
            if hasattr(self.user, "GetDpiForSystem"):
                dpi = self.user.GetDpiForSystem()
            else:
                self.user.GetDC.restype = P
                dc = self.user.GetDC(None)
                try:
                    dpi = C.windll.gdi32.GetDeviceCaps(P(dc), 88)
                finally:
                    self.user.ReleaseDC(None, P(dc))
            return (rect.left, rect.top, rect.right, rect.bottom), dpi or 96
        finally:
            if old:
                change(old)

    def title(self, hwnd):
        buf = C.create_unicode_buffer(2048)
        self.user.GetWindowTextW(hwnd, buf, len(buf))
        return buf.value

    def process_name(self, hwnd):
        pid = W.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        handle = self.kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ""
        try:
            buf = C.create_unicode_buffer(32768)
            size = W.DWORD(len(buf))
            if self.kernel.QueryFullProcessImageNameW(handle, 0, buf, C.byref(size)):
                return Path(buf.value).name
            return ""
        finally:
            self.kernel.CloseHandle(handle)

    def external(self, hwnd):
        pid = W.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        return pid.value and pid.value != os.getpid()

    def remember(self):
        hwnd = self.user.GetForegroundWindow()
        if hwnd and self.external(hwnd):
            self.previous = hwnd

    def listen(self, toggle, focus=None):
        registered = self.user.RegisterHotKey(None, 1, 0x4001, ord("I"))
        if not registered:
            print("Alt+I 已被占用，可点击胶囊展开。", flush=True)
        msg = W.MSG()
        last = None
        try:
            while not self.closed.wait(.06):
                hwnd = self.user.GetForegroundWindow()
                if hwnd and self.external(hwnd):
                    self.previous = hwnd
                    observation = hwnd, self.title(hwnd)
                    if focus and observation != last:
                        focus(hwnd, self.process_name(hwnd), observation[1])
                    last = observation
                else:
                    last = None
                if self.user.PeekMessageW(C.byref(msg), None, 0x312, 0x312, 1):
                    toggle()
        finally:
            if registered:
                self.user.UnregisterHotKey(None, 1)

    def clipboard(self, text):
        content = text.encode("utf-16-le") + b"\0\0"
        handle = self.kernel.GlobalAlloc(2, len(content))
        if not handle:
            return False
        try:
            dest = self.kernel.GlobalLock(handle)
            if not dest:
                return False
            C.memmove(dest, content, len(content))
            self.kernel.GlobalUnlock(handle)
            # An owned window is required after EmptyClipboard to set clipboard data.
            owner = self.user.GetForegroundWindow()
            if not owner or not self.user.OpenClipboard(owner):
                return False
            try:
                if self.user.EmptyClipboard() and self.user.SetClipboardData(13, handle):
                    handle = None
                    return True
            finally:
                self.user.CloseClipboard()
        finally:
            if handle:
                self.kernel.GlobalFree(handle)
        return False

    def paste_anchored(self, target_hwnd, expected_project, still_bound=None):
        projects = dict(self.project_index()) if hasattr(self, "project_index") else {}
        projects.setdefault(expected_project, expected_project)
        def matches():
            if still_bound and not still_bound():
                return False
            title = self.title(target_hwnd)
            _, matched = match_window_to_project("", title, projects)
            return bool(title and (not expected_project or matched == projects[expected_project]))
        if not target_hwnd or not self.user.IsWindow(target_hwnd) or not self.external(target_hwnd) or not matches():
            return False
        return self.paste(target_hwnd, matches)

    def paste(self, hwnd, verify=None):
        if not hwnd or not self.user.IsWindow(hwnd) or not self.external(hwnd):
            return False
        self.user.SetForegroundWindow(hwnd)
        for _ in range(12):
            if self.user.GetForegroundWindow() == hwnd:
                break
            time.sleep(.02)
        if (verify and not verify()) or self.user.GetForegroundWindow() != hwnd:
            return False
        keys = [(0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)]
        inputs = (Input * len(keys))(*(Input(1, InputData(key=Key(k, 0, f, 0, 0))) for k, f in keys))
        return self.user.SendInput(len(inputs), inputs, C.sizeof(Input)) == len(inputs)

"""Windows focus tracking, global hotkey and Unicode clipboard paste."""
import ctypes as C
from ctypes import wintypes as W
import os
import threading
import time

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


class Windows:
    def __init__(self):
        self.user = C.WinDLL("user32", use_last_error=True)
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        for lib, name, result, args in [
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

    def external(self, hwnd):
        pid = W.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        return pid.value and pid.value != os.getpid()

    def remember(self):
        hwnd = self.user.GetForegroundWindow()
        if hwnd and self.external(hwnd):
            self.previous = hwnd

    def listen(self, toggle):
        registered = self.user.RegisterHotKey(None, 1, 0x4001, ord("I"))
        if not registered:
            print("Alt+I 已被占用，可点击胶囊展开。", flush=True)
        msg = W.MSG()
        try:
            while not self.closed.wait(.06):
                self.remember()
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

    def paste(self, hwnd):
        if not hwnd or not self.user.IsWindow(hwnd) or not self.external(hwnd):
            return False
        self.user.SetForegroundWindow(hwnd)
        for _ in range(12):
            if self.user.GetForegroundWindow() == hwnd:
                break
            time.sleep(.02)
        if self.user.GetForegroundWindow() != hwnd:
            return False
        keys = [(0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)]
        inputs = (Input * len(keys))(*(Input(1, InputData(key=Key(k, 0, f, 0, 0))) for k, f in keys))
        return self.user.SendInput(len(inputs), inputs, C.sizeof(Input)) == len(inputs)

"""Optional idle cursor movement on the interactive Windows desktop."""
import ctypes
from ctypes import wintypes
import random
import threading
import time


class LastInput(ctypes.Structure):
    _fields_ = [("size", wintypes.UINT), ("tick", wintypes.DWORD)]


class Screen:
    def __init__(self):
        self.enabled = False
        self._lock = threading.Lock()
        self._due = 0.0
        self._user = ctypes.windll.user32
        self._user.OpenInputDesktop.restype = wintypes.HANDLE
        self._user.CloseDesktop.argtypes = [wintypes.HANDLE]
        self._user.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]

    def set_enabled(self, enabled):
        with self._lock:
            self.enabled = enabled
            self._due = 0.0

    def _desktop_active(self):
        desktop = self._user.OpenInputDesktop(0, False, 1)
        if not desktop:
            return False
        try:
            name = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD()
            return bool(self._user.GetUserObjectInformationW(
                desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)
            )) and name.value.casefold() == "default"
        finally:
            self._user.CloseDesktop(desktop)

    def _input_tick(self):
        info = LastInput(ctypes.sizeof(LastInput), 0)
        if self._user.GetLastInputInfo(ctypes.byref(info)):
            return info.tick
        return None

    def poll(self):
        with self._lock:
            if not self.enabled or time.monotonic() < self._due:
                return
            tick = self._input_tick()
            now = ctypes.windll.kernel32.GetTickCount()
            if tick is None or ((now - tick) & 0xffffffff) < 60000:
                return
            if not self._desktop_active():
                return
            start = wintypes.POINT()
            if not self._user.GetCursorPos(ctypes.byref(start)):
                return
            x = start.x + (random.randint(-3, 3) or 2)
            y = start.y + (random.randint(-3, 3) or -2)
            if self._user.SetCursorPos(x, y):
                moved_tick = self._input_tick()
                time.sleep(0.110)
                current = wintypes.POINT()
                if (self._desktop_active() and moved_tick == self._input_tick()
                        and self._user.GetCursorPos(ctypes.byref(current))
                        and (current.x, current.y) == (x, y)):
                    self._user.SetCursorPos(start.x, start.y)
            self._due = time.monotonic() + random.randint(10, 27) + random.randint(10, 27)

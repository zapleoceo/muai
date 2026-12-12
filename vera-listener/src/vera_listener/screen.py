"""Optional idle cursor movement on the interactive Windows desktop."""
import ctypes
import random
import threading
import time
from ctypes import wintypes


# Offsets from the starting point, in pixels.
PATH = ((0, 2), (-2, 2), (-2, 4), (0, 4), (0, 2), (2, 2), (2, 0), (0, 0))


class LastInput(ctypes.Structure):
    _fields_ = [("size", wintypes.UINT), ("tick", wintypes.DWORD)]


class Screen:
    def __init__(self):
        self.enabled = False
        self._lock = threading.Lock()
        self._cancel = threading.Event()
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
            self._cancel.set()
            self._cancel = threading.Event()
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
            cancel = self._cancel
            self._due = time.monotonic() + random.randint(10, 27) + random.randint(10, 27)

        previous = (start.x, start.y)
        for index, (dx, dy) in enumerate(PATH):
            if index and cancel.wait(0.2):
                return
            with self._lock:
                if cancel.is_set() or not self._desktop_active():
                    return
                current = wintypes.POINT()
                if not self._user.GetCursorPos(ctypes.byref(current)):
                    return
                if (current.x, current.y) != previous or self._input_tick() != tick:
                    return
                previous = (start.x + dx, start.y + dy)
                if not self._user.SetCursorPos(*previous):
                    return
                tick = self._input_tick()
                if tick is None:
                    return

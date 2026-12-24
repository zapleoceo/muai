"""Рабочий стол Windows для «Экрана»: простой, блокировка, положение курсора."""
from __future__ import annotations

import ctypes
from ctypes import wintypes

DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2
WTS_CURRENT_SESSION = 0xFFFFFFFF
WTS_SESSION_INFO_EX = 25
WTS_ACTIVE = 0
WTS_UNLOCKED = 1
# Левая, правая, средняя и две боковые кнопки мыши.
MOUSE_BUTTONS = (0x01, 0x02, 0x04, 0x05, 0x06)


class _LastInput(ctypes.Structure):
    _fields_ = [("size", wintypes.UINT), ("tick", wintypes.DWORD)]


class _SessionInfo(ctypes.Structure):
    """Начало WTSINFOEXW: данные уровня 1 выровнены на 8 байт."""

    _fields_ = [("level", wintypes.DWORD), ("_pad", wintypes.DWORD),
                ("session", wintypes.ULONG), ("state", ctypes.c_int),
                ("flags", wintypes.LONG)]


class Desktop:
    def __init__(self) -> None:
        # Свои экземпляры библиотек: у общего ctypes.windll типы аргументов одни
        # на процесс, и правка здесь задела бы трей и захват звука.
        user = ctypes.WinDLL("user32")
        user.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user.OpenInputDesktop.restype = wintypes.HANDLE
        user.CloseDesktop.argtypes = [wintypes.HANDLE]
        user.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD)]
        user.GetLastInputInfo.argtypes = [ctypes.POINTER(_LastInput)]
        user.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        user.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user.GetAsyncKeyState.restype = ctypes.c_short
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetTickCount.restype = wintypes.DWORD
        wts = ctypes.WinDLL("wtsapi32")
        wts.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
        wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wts.WTSFreeMemory.restype = None
        self._user, self._kernel, self._wts = user, kernel, wts

    def available(self) -> bool:
        """Сеанс открыт, и ввод идёт на обычный стол, а не на блокировку или UAC."""
        return self._unlocked() and self._input_desktop() == "default"

    def _unlocked(self) -> bool:
        data, size = ctypes.c_void_p(), wintypes.DWORD()
        if not self._wts.WTSQuerySessionInformationW(
                None, WTS_CURRENT_SESSION, WTS_SESSION_INFO_EX,
                ctypes.byref(data), ctypes.byref(size)):
            return False
        try:
            if size.value < ctypes.sizeof(_SessionInfo):
                return False
            info = _SessionInfo.from_address(data.value)
            return (info.level, info.state, info.flags) == (1, WTS_ACTIVE, WTS_UNLOCKED)
        finally:
            self._wts.WTSFreeMemory(data)

    def _input_desktop(self) -> str | None:
        desktop = self._user.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
        if not desktop:
            return None
        try:
            name = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD()
            ok = self._user.GetUserObjectInformationW(
                desktop, UOI_NAME, name, ctypes.sizeof(name), ctypes.byref(needed))
            return name.value.casefold() if ok else None
        finally:
            self._user.CloseDesktop(desktop)

    def input_tick(self) -> int | None:
        info = _LastInput(ctypes.sizeof(_LastInput), 0)
        return info.tick if self._user.GetLastInputInfo(ctypes.byref(info)) else None

    def now_tick(self) -> int:
        return self._kernel.GetTickCount()

    def button_down(self) -> bool:
        return any(self._user.GetAsyncKeyState(key) < 0 for key in MOUSE_BUTTONS)

    def cursor(self) -> tuple[int, int] | None:
        point = wintypes.POINT()
        return (point.x, point.y) if self._user.GetCursorPos(ctypes.byref(point)) else None

    def move(self, target: tuple[int, int]) -> bool:
        return bool(self._user.SetCursorPos(*target))

"""Read the Acer hold and cancellation state without intercepting input."""
from __future__ import annotations

from ctypes import wintypes

from vera_listener.windesktop import Desktop


class ButtonDesktop(Desktop):
    def __init__(self) -> None:
        super().__init__()
        self._user.GetForegroundWindow.restype = wintypes.HWND

    def ptt_down(self) -> bool:
        return bool(self._user.GetAsyncKeyState(0x86) & 0x8000)  # VK_F23

    def ptt_cancel(self) -> bool:
        return bool(self._user.GetAsyncKeyState(0x1B) & 0x8000)  # Escape

    def ptt_focus(self) -> int:
        return self._user.GetForegroundWindow() or 0

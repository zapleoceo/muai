"""Ход CLI не должен пережить слушателя: иначе старый и новый ход правят одну папку.

Windows: слушатель состоит в Job Object с kill-on-close. Дети наследуют задание, поэтому ОС
завершит их при любой смерти слушателя. У каждого хода ещё своё вложенное задание: по нему
завершаются таймаут и фоновые остатки. Завершается только состав задания, поиска по pid нет.

POSIX: ход запускает привязь `room_leash.py` в своей группе процессов. Канал между ней и слушателем
закрывается при любой смерти слушателя, и привязь завершает потомков хода. На случай, когда погибла
и она, pid и время её запуска хранятся в состоянии: `reap` завершает группу только при совпадении
обоих значений.
"""
from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

STOP_WAIT_S = 15.0
_KILL_ON_CLOSE = 0x2000
_EXTENDED_LIMITS = 9


class GuardError(RuntimeError):
    """Нельзя доказать, что прошлый ход остановлен. Новый запускать нельзя."""


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _Limits(ctypes.Structure):
    _fields_ = [
        ("Basic", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _kernel() -> Any:
    api = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    api.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    api.CreateJobObjectW.restype = wintypes.HANDLE
    api.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    api.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.GetCurrentProcess.restype = wintypes.HANDLE
    return api


class Job:
    """Windows Job Object: закрытие последнего handle завершает всех участников."""

    def __init__(self) -> None:
        self._api = _kernel()
        self._handle = self._api.CreateJobObjectW(None, None)
        if not self._handle:
            raise GuardError("CreateJobObject failed")
        limits = _Limits()
        limits.Basic.LimitFlags = _KILL_ON_CLOSE
        if not self._api.SetInformationJobObject(
                self._handle, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise GuardError("SetInformationJobObject failed")

    def add(self, handle: int) -> None:
        if not self._api.AssignProcessToJobObject(self._handle, handle):
            raise GuardError("AssignProcessToJobObject failed")

    def adopt_self(self) -> None:
        self.add(self._api.GetCurrentProcess())

    def kill(self) -> None:
        if not self._api.TerminateJobObject(self._handle, 1):
            raise GuardError("TerminateJobObject failed")

    def close(self) -> None:
        if self._handle:
            self._api.CloseHandle(self._handle)
            self._handle = None


#: Живёт до конца процесса: закрытие завершило бы и самого слушателя.
_own_job: Job | None = None


def adopt_children() -> None:
    """Windows: все будущие потомки слушателя завершатся вместе с ним."""
    global _own_job
    if os.name != "nt" or _own_job is not None:
        return
    job = Job()
    try:
        job.adopt_self()
    except GuardError:
        job.close()
        raise
    _own_job = job


class Leash:
    """POSIX: канал, закрытие которого завершает ход вместе со всеми потомками."""

    def __init__(self) -> None:
        self.child_end, self._own_end = os.pipe()

    def wrap(self, argv: list[str]) -> list[str]:
        script = Path(__file__).with_name("room_leash.py")
        return [sys.executable, "-I", str(script), str(self.child_end), *argv]

    def attached(self) -> None:
        """Ход запущен или не запустился: его конец канала слушателю больше не нужен."""
        os.close(self.child_end)

    def release(self) -> None:
        if self._own_end >= 0:
            os.close(self._own_end)
            self._own_end = -1


def process_mark(pid: int) -> str | None:
    """Время запуска процесса. Один pid ничего не доказывает: ОС выдаёт его повторно."""
    done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                          timeout=10, check=False, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    return done.stdout.strip() or None


def identify(pid: int) -> dict[str, Any] | None:
    """Приметы хода для `reap`. В Windows не нужны: там за детей отвечает задание."""
    if os.name == "nt":
        return None
    try:
        mark = process_mark(pid)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GuardError("cannot read the start time of the turn") from exc
    if mark is None:
        raise GuardError("cannot read the start time of the turn")
    return {"pid": pid, "started": mark}


def reap(child: dict[str, Any] | None, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Завершить ход, оставшийся от упавшего слушателя. Чужой процесс не трогаем."""
    if os.name == "nt" or not child:
        return False
    pid, started = child.get("pid"), child.get("started")
    if type(pid) is not int or pid <= 1 or not started:
        return False
    try:
        if process_mark(pid) != started or os.getpgid(pid) != pid:
            return False
        os.killpg(pid, signal.SIGKILL)
        for _ in range(int(STOP_WAIT_S)):
            if process_mark(pid) != started:
                return True
            sleep(1.0)
    except ProcessLookupError:
        return True
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GuardError("cannot stop the previous turn") from exc
    raise GuardError("the previous turn is still running")

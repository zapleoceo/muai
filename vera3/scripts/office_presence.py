"""Хук Claude Code и Codex: записывает, какая сессия и что с ней случилось, и сразу выходит.

В запись идут только номер сессии, событие, номер процесса клиента и номер подключения к Офису без секрета. Текст запроса, папка и
ответ инструмента не сохраняются. Отправляет записи office_presence_watch.py, хук лишь поднимает его.
Любой сбой молчит: сигнал не должен мешать сессии. Только стандартная библиотека, запуск `python -I -S`."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home() / ".vera" / "presence"
#: Наблюдатель отмечается каждую секунду; дольше молчит только остановленный.
ALIVE_S = 10
#: Файл-просьба установщика: наблюдатель, увидев его, выходит.
STOP = "stop"
#: node: Claude Code и Codex, поставленные через npm.
CLIENTS = ("claude", "codex", "node")
_HANDLE = re.compile(r"instance\W{1,12}(li_[0-9a-f]{16})~")


def instance_of(event: dict) -> str | None:
    """Номер подключения из вызова Офиса. Секрет после `~` остаётся здесь."""
    for part in (event.get("tool_response"), event.get("tool_input")):
        if part and (found := _HANDLE.search(json.dumps(part))):
            return found.group(1)
    return None


def _processes() -> dict[int, tuple[int, str]]:
    """{процесс: (родитель, имя программы)}."""
    if os.name != "nt":
        lines = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True, timeout=2,
                               check=False).stdout.splitlines()
        rows = (line.split(None, 2) for line in lines)
        return {int(row[0]): (int(row[1]), Path(row[2]).name) for row in rows if len(row) == 3}
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("name", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for name in ("Process32FirstW", "Process32NextW"):
        getattr(kernel, name).argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    snapshot = wintypes.HANDLE(kernel.CreateToolhelp32Snapshot(2, 0))  # TH32CS_SNAPPROCESS
    entry, found = Entry(size=ctypes.sizeof(Entry)), {}
    try:
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found[entry.pid] = (entry.parent, entry.name)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return found


def program() -> int | None:
    """Процесс клиента, запустившего хук: он умирает вместе с сессией. Между ними может стоять оболочка."""
    try:
        known, pid = _processes(), os.getppid()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    for _ in range(6):
        parent, name = known.get(pid, (0, ""))
        if name.lower().removesuffix(".exe") in CLIENTS:
            return pid
        pid = parent
    return None


def note(kind: str, event: dict) -> dict | None:
    session, name = event.get("session_id"), event.get("hook_event_name")
    if not isinstance(session, str) or not isinstance(name, str):
        return None
    folder = str(Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")) if kind == "claude" else None
    return {"kind": kind, "session": session, "agent": event.get("agent_id"), "event": name,
            "instance": instance_of(event), "folder": folder, "pid": program()}


def save(home: Path, record: dict) -> None:
    events = home / "events"
    events.mkdir(parents=True, exist_ok=True)
    path = events / f"{time.time_ns():020d}-{os.getpid()}"
    path.with_suffix(".tmp").write_text(json.dumps(record), encoding="utf-8")
    path.with_suffix(".tmp").replace(path.with_suffix(".json"))


def watcher_alive(home: Path) -> bool:
    try:
        return time.time() - (home / "alive").stat().st_mtime < ALIVE_S
    except OSError:
        return False


def start_watcher(folder: Path = Path(__file__).parent, python: str = sys.executable) -> None:
    """Отвязанный процесс: он переживает сессию, которая его подняла, и сообщает о её конце."""
    command = [python, "-I", "-S", str(folder / "office_presence_watch.py")]
    streams = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)
    if os.name != "nt":
        subprocess.Popen(command, start_new_session=True, cwd=Path.home(), **streams)
        return
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    for extra in (subprocess.CREATE_BREAKAWAY_FROM_JOB, 0):
        try:
            subprocess.Popen(command, creationflags=flags | extra, cwd=Path.home(), **streams)
            return
        except OSError:  # задание Windows может не отпускать дочерние процессы
            continue


def main() -> None:
    event = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    record = note(sys.argv[1] if len(sys.argv) > 1 else "claude", event)
    if record is None:
        return
    save(HOME, record)
    if not watcher_alive(HOME):
        start_watcher()


if __name__ == "__main__":
    try:
        main()
    except Exception:  # сбой сигнала не касается сессии
        pass

"""Что наблюдатель знает о сессиях этого компьютера: события хуков, файлы Claude Code и живость процессов."""
from __future__ import annotations

import json
import os
from pathlib import Path

WORKING, FREE, CLOSED = "working", "free", "closed"
_RANK = {CLOSED: 0, FREE: 1, WORKING: 2}
EVENTS = {"SessionStart": FREE, "UserPromptSubmit": WORKING, "PreToolUse": WORKING, "PostToolUse": WORKING,
          "SubagentStart": WORKING, "Stop": FREE, "Interrupt": FREE, "SubagentStop": CLOSED, "SessionEnd": CLOSED}
KEEP_S = 7 * 24 * 3600
#: Поток Codex без событий столько времени закрыт: отдельного процесса у него нет.
CODEX_QUIET_S = 24 * 3600
#: Файл сессии читается и посреди записи; закрыта та, чей файл не вернулся.
MISSING_S = 5
#: Ни файла, ни процесса не видно: сессии верят столько после последнего события.
BLIND_S = 90
#: Начало и конец хода в журнале Codex. Он ведёт его сам, даже когда хук конца хода не пришёл.
TURNS = {"task_started": WORKING, "task_complete": FREE, "turn_aborted": FREE}
_TURN_BYTES = tuple(f'"{name}"'.encode() for name in TURNS)
#: Вид события стоит в начале строки. Журнал бывает в десятки мегабайт, первое чтение берёт только его хвост.
HEAD_B, TAIL_B = 200, 4 * 1024 * 1024


def process_alive(pid: int, since: float) -> bool:
    """Жив ли процесс, записавший файл в момент since. Номер, занятый новым процессом, не считается."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code, born, rest = wintypes.DWORD(), wintypes.FILETIME(), wintypes.FILETIME()
        kernel.GetExitCodeProcess(wintypes.HANDLE(handle), ctypes.byref(code))
        kernel.GetProcessTimes(wintypes.HANDLE(handle), ctypes.byref(born), ctypes.byref(rest),
                               ctypes.byref(rest), ctypes.byref(rest))
        started = ((born.dwHighDateTime << 32) + born.dwLowDateTime) / 1e7 - 11644473600
        return code.value == 259 and started <= since + 1  # STILL_ACTIVE
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


def claude_processes(folder: Path) -> dict[str, str]:
    """{номер сессии: состояние} из sessions/<pid>.json. Файл пишет сам Claude Code, формат не обещан:
    без понятных полей остаются события хуков. Прерывание хода видно только здесь."""
    found: dict[str, str] = {}
    for path in folder.glob("sessions/*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            session, status = data["sessionId"], data["status"]
            live = process_alive(int(data["pid"]), path.stat().st_mtime)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        state = CLOSED if not live else FREE if status == "idle" else WORKING
        if _RANK[state] >= _RANK.get(found.get(session, CLOSED), 0):
            found[session] = state
    return found


def turn_mark(path: Path, start: int) -> tuple[int, str | None, str | None]:
    """(где остановились, последняя отметка хода после start, номер её хода). Остальные строки журнала пропускаются."""
    size, mark, turn = path.stat().st_size, None, None
    if size == start:
        return start, None, None
    with path.open("rb") as file:
        file.seek(start if 0 <= start < size else max(0, size - TAIL_B))
        while line := file.readline():
            if not line.endswith(b"\n"):  # строка ещё пишется
                return file.tell() - len(line), mark, turn
            if any(name in line[:HEAD_B] for name in _TURN_BYTES):
                try:
                    data = json.loads(line)["payload"]
                    if data["type"] in TURNS:
                        mark, turn = TURNS[data["type"]], data.get("turn_id")
                except (ValueError, KeyError, TypeError):
                    continue
        return file.tell(), mark, turn


class Sessions:
    """Ключ записи: сессия или её субагент. У субагента своё подключение к Офису и свой конец."""

    def __init__(self, saved: dict | None = None) -> None:
        self.items: dict[str, dict] = saved if isinstance(saved, dict) else {}

    def apply(self, record: dict, now: float) -> None:
        state = EVENTS.get(record.get("event", ""))
        if state is None or not record.get("session"):
            return
        key = f"{record['session']}/{record['agent']}" if record.get("agent") else record["session"]
        item = self.items.setdefault(key, {"session": record["session"], "kind": record.get("kind"), "instance": None})
        item.update(state=state, at=now, folder=record.get("folder"), agent=bool(record.get("agent")), missing=None,
                    pid=record.get("pid"))
        item["instance"] = record.get("instance") or item["instance"]
        item["turn"] = record.get("turn") or item.get("turn")
        if (journal := record.get("journal")) and journal != item.get("journal"):
            item.update(journal=journal, read=-1, file=None)

    def refresh(self, now: float, codex_running: bool) -> None:
        folders = {item["folder"] for item in self.items.values()
                   if item["kind"] == "claude" and item.get("folder")}
        seen = {folder: claude_processes(Path(folder)) for folder in folders}
        for key, item in list(self.items.items()):
            if now - item["at"] > KEEP_S or item["state"] == CLOSED and not item["instance"]:
                del self.items[key]
            elif item["kind"] == "codex":
                if self._lost(item, now) or not codex_running or now - item["at"] > CODEX_QUIET_S:
                    item["state"] = CLOSED
                elif item.get("journal") and item["state"] != CLOSED:
                    self._journal(item, now)
            elif state := seen.get(item["folder"], {}).get(item["session"]):
                item["missing"], item["file"] = None, True
                if not item["agent"] or item["state"] != CLOSED:
                    item["state"] = state
            elif item.get("file"):
                self._missed(item, now)
            elif self._lost(item, now):
                item["state"] = CLOSED

    @staticmethod
    def _missed(item: dict, now: float) -> None:
        item["missing"] = item["missing"] or now
        if now - item["missing"] > MISSING_S:
            item["state"] = CLOSED

    def _journal(self, item: dict, now: float) -> None:
        path = Path(item["journal"])
        try:
            if item["state"] != WORKING:
                path.stat()
            else:
                item["read"], mark, turn = turn_mark(path, item["read"])
                # Конец прошлого хода не гасит новый: хук его начала приходит раньше записи в журнал.
                if mark == FREE and (not turn or not item["turn"] or turn == item["turn"]):
                    item["state"] = FREE
        except FileNotFoundError:
            if item.get("file"):  # новый разговор получает файл не сразу
                self._missed(item, now)
            return
        except OSError:
            return
        item["missing"], item["file"] = None, True

    @staticmethod
    def _lost(item: dict, now: float) -> bool:
        if pid := item.get("pid"):
            return not process_alive(pid, item["at"])
        return now - item["at"] > BLIND_S

    def has(self, kind: str) -> bool:
        return any(item["kind"] == kind and item["state"] != CLOSED for item in self.items.values())

    def clients(self) -> set[tuple[str, str | None]]:
        """Программы, чьи сессии вошли в Офис: (вид, папка настроек). У каждой свой ключ."""
        return {(item["kind"], item["folder"]) for item in self.items.values() if item["instance"]}

    def states(self, client: tuple[str, str | None] | None = None) -> dict[str, str]:
        """{подключение: состояние}. Одно подключение у нескольких сессий: решает самая занятая."""
        found: dict[str, str] = {}
        for item in self.items.values():
            if client and client != (item["kind"], item["folder"]):
                continue
            if (ident := item["instance"]) and _RANK[item["state"]] >= _RANK.get(found.get(ident, CLOSED), 0):
                found[ident] = item["state"]
        return found

"""Привязь хода в Linux и macOS: запускает CLI и завершает всех его потомков.

    python room_leash.py <дескриптор> <команда> [аргументы]

Слушатель держит другой конец канала. Когда слушатель умирает любым способом, ОС закрывает
канал, и привязь завершает ход сама, не дожидаясь следующего запуска слушателя. Остатки хода
она завершает и после обычного выхода CLI.

В Linux осиротевшие потомки переходят к привязи (PR_SET_CHILD_SUBREAPER), поэтому уход в свою
сессию их не спасает. В macOS такого механизма нет: процесс, который полностью отделился
двойным fork, останется работать.
"""
from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import threading
import time

_SET_CHILD_SUBREAPER = 36
_ROUNDS, _PAUSE_S = 50, 0.1
EXIT_CUT = 137


def adopt_orphans() -> None:
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(_SET_CHILD_SUBREAPER, 1, 0, 0, 0)


def descendants(root: int) -> list[int]:
    """Потомки процесса по таблице ОС. Сам вызов ps в список не попадает."""
    # Отдельные -o: в записи «pid=,ppid=» всё после первого знака равенства стало бы заголовком.
    with subprocess.Popen(["ps", "-A", "-o", "pid=", "-o", "ppid="], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True) as listing:
        table, _ = listing.communicate(timeout=10)
    children: dict[int, list[int]] = {}
    for line in table.splitlines():
        pid, parent = (int(part) for part in line.split())
        children.setdefault(parent, []).append(pid)
    found: list[int] = []
    queue = [root]
    while queue:
        for pid in children.get(queue.pop(), []):
            if pid != listing.pid:
                found.append(pid)
                queue.append(pid)
    return found


def _bury() -> None:
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass


def sweep() -> None:
    """Завершить всех потомков. Без ps остаётся группа процессов вместе с самой привязью."""
    for _ in range(_ROUNDS):
        _bury()
        try:
            alive = descendants(os.getpid())
        except (OSError, ValueError, subprocess.TimeoutExpired):
            os.killpg(os.getpgrp(), signal.SIGKILL)
            return
        if not alive:
            return
        for pid in alive:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(_PAUSE_S)


def _watch(leash: int) -> None:
    while os.read(leash, 1):
        pass
    sweep()
    os._exit(EXIT_CUT)


def main(argv: list[str]) -> int:
    adopt_orphans()
    cli = subprocess.Popen(argv[1:])
    threading.Thread(target=_watch, args=(int(argv[0]),), daemon=True).start()
    code = cli.wait()
    sweep()
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Файл состояния клиента исполнителя: handle экземпляра, один процесс на файл.

Handle — секрет экземпляра, поэтому файл создаётся с правами 0600 с момента создания и
заменяется атомарно (временный файл рядом → os.replace). Второй процесс на тот же файл
получает StateBusy: блокировка на соседнем .lock снимается ОС, даже если первый упал.
Битое или чужого формата содержимое — «нет сохранённого handle» (room #8825)."""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from types import TracebackType
from typing import Any

STATE_FILE = Path.home() / ".vera" / "office_executor.json"


def read_private(path: Path) -> dict[str, Any]:
    """Содержимое приватного JSON. Нет файла или он битый: пустой словарь."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_private(path: Path, data: dict[str, Any]) -> None:
    """Атомарная замена файла с правами 0600."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class StateBusy(RuntimeError):
    """Файл состояния уже держит другой процесс клиента."""


def _lock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise StateBusy("another office executor client holds the state file") from exc


class StateFile:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock_fd: int | None = None

    def __enter__(self) -> StateFile:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            _lock(fd)
        except StateBusy:
            os.close(fd)
            raise
        self._lock_fd = fd
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def load(self) -> str | None:
        instance = read_private(self.path).get("instance")
        return instance if isinstance(instance, str) and "~" in instance else None

    def save(self, instance: str) -> None:
        write_private(self.path, {"instance": instance})

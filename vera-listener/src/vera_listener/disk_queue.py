"""Общее у трёх очередей на диске: запись файлов, имена в failed/ и паузы повтора.

Очереди три — сессии (`outbox.py`, отправка `sender.py`), поручения
(`command_outbox.py`) и клипы поручений (`command_audio_outbox.py`). До этапа
8 пульта каждая писала файл, искала свободное имя и считала паузу повтора
сама. Отличия очередей — в настройке, а не в копии кода:

- первая и предельная пауза — `RetrySchedule(first_s, max_s)`;
- от какого момента считать паузу — аргумент `now` у `RetrySchedule.pause`;
- имя временного файла — аргумент `tmp` у `write_atomic`.

Форматы, имена и каталоги файлов здесь не задаются: их держит каждая очередь,
и прежние файлы на диске читаются как раньше.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


class BrokenQueueFile(ValueError):
    """Файл очереди повреждён: слать нечего, удалять нельзя — только в failed/."""


def write_synced(path: Path, data: bytes) -> None:
    """Записать байты и дождаться диска (fsync). Без переименования."""
    with path.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def write_atomic(path: Path, data: bytes, tmp: Path) -> None:
    """Записать через временный файл `tmp` и атомарно переименовать в `path`.

    Читатель видит либо прежний файл, либо новый целиком, но не половину.
    `OSError` уходит вызывающему, временный файл тогда может остаться.
    """
    write_synced(tmp, data)
    os.replace(tmp, path)


def reason_path(path: Path) -> Path:
    """`<имя>.reason` рядом с файлом в failed/ — код отказа без тела ответа."""
    return path.with_name(path.name + ".reason")


def free_name(folder: Path, name: str) -> Path:
    """`folder/name`, а если занято — `<имя>-2<расширение>`, `-3`, …

    Занятым считается и имя, у которого осталась только причина `.reason`.
    """
    target = folder / name
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 1
    while target.exists() or reason_path(target).exists():
        n += 1
        target = folder / f"{stem}-{n}{suffix}"
    return target


def read_object(path: Path) -> dict[str, Any]:
    """Файл с одним JSON-объектом. Пустой, оборванный, не UTF-8 или не объект —
    `BrokenQueueFile`; ошибка чтения (`OSError`) уходит вызывающему."""
    try:
        value = json.loads(path.read_bytes().decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise BrokenQueueFile(type(e).__name__) from e
    if not isinstance(value, dict):
        raise BrokenQueueFile("не объект")
    return value


class RetrySchedule:
    """Паузы повтора по записям очереди: ключ → (когда можно снова, пауза).

    Пауза своя у каждой записи: одна со стабильной ошибкой не держит
    остальные. Каждый сбой удваивает паузу, от `first_s` до `max_s`. Срок
    живёт только в памяти: после перезапуска все записи пробуются сразу.
    """

    def __init__(self, first_s: float, max_s: float):
        self.first_s = first_s
        self.max_s = max_s
        self._entries: dict[str, tuple[float, float]] = {}

    def next_pause(self, pause_s: float) -> float:
        """Следующая пауза после `pause_s`: вдвое длиннее, в пределах."""
        return min(max(self.first_s, pause_s * 2), self.max_s)

    def due(self, key: str, default: float = 0.0) -> float:
        """Когда запись можно пробовать снова; без паузы — `default`."""
        entry = self._entries.get(key)
        return default if entry is None else entry[0]

    def waiting(self, key: str, now: float) -> bool:
        return self.due(key) > now

    def pause(self, key: str, now: float) -> float:
        """Записать сбой в момент `now`. → новая пауза в секундах."""
        _, delay = self._entries.get(key, (0.0, 0.0))
        delay = self.next_pause(delay)
        self._entries[key] = (now + delay, delay)
        return delay

    def forget(self, key: str) -> None:
        """Запись ушла или отложена — её пауза больше не нужна."""
        self._entries.pop(key, None)

    def keep_only(self, keys: set[str]) -> None:
        self._entries = {k: v for k, v in self._entries.items() if k in keys}

    def soonest(self, default: float) -> float:
        """Ближайший срок среди всех пауз; пауз нет — `default`."""
        return min((due for due, _ in self._entries.values()), default=default)

    def __contains__(self, key: object) -> bool:
        return key in self._entries

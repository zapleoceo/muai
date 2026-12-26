"""Отложенные сессии: failed/ с причиной отказа и возврат в очередь.

Часть `Outbox` (см. outbox.py): каталоги и `_mine` заводит его `__init__`,
здесь — только что попадает в failed/ и что оттуда возвращается.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from vera_listener.disk_queue import free_name, reason_path, write_atomic
from vera_listener.gateway_http import reply_kind

log = logging.getLogger("listener.outbox")


class FailedSessions:
    """`park` и `requeue_failed` очереди сессий."""

    ready_dir: Path
    failed_dir: Path
    _mine: set[Path]

    def park(self, path: Path, reason: str, *, code: int | None = None) -> Path:
        """Ядовитое сообщение — в failed/, чтобы не держало очередь вечно.

        Рядом ложится `<имя>.reason` с кодом ответа (без тела: оно может
        цитировать реплики). По нему `requeue_failed` отличает поправимый отказ
        от негодного тела; до VOI-10 код нигде не хранился. Повреждённый файл
        ложится сюда же с `code: null` и причиной в `kind`.

        Файл с тем же именем в failed/ не перезаписывается: новый получает
        имя `<имя>-2.jsonl` и т. д. → куда лёг файл.
        """
        kind = reply_kind(reason)
        log.warning("сессия %s отложена в failed: %s", path.name, kind)
        target = free_name(self.failed_dir, path.name)
        os.replace(path, target)
        self._mine.discard(path)
        _write_reason(target, {"code": code, "kind": kind,
                               "parked_at": datetime.now().astimezone().isoformat()})
        return target

    def requeue_failed(self, codes: frozenset[int]) -> tuple[int, int]:
        """Вернуть в очередь отложенные с кодом из `codes`. → (вернули, без причины).

        Ничего не удаляет. Файл без сохранённой причины (лёг в failed/ до
        VOI-10) или с негодной причиной (`{"code": []}`) остаётся на месте:
        угадывать код нельзя, негодное тело ушло бы снова. Повторный вызов
        ничего не повторяет: вернувшийся файл с этими кодами в failed/ больше
        не попадает. Ошибка одного файла (занят, нет прав) пропускает только
        его: он вернётся при следующем запуске.
        """
        back = unknown = 0
        for path in sorted(self.failed_dir.glob("*.jsonl")):
            try:
                reason = _read_reason(path)
                code = None if reason is None else reason.get("code")
                if reason is None or (code is not None and not _is_code(code)):
                    unknown += 1
                    continue
                if code not in codes:
                    continue
                target = self.ready_dir / path.name
                if target.exists():
                    log.warning("сессия %s уже есть в очереди — копия в failed "
                                "остаётся на месте", path.name)
                    continue
                os.replace(path, target)
                back += 1
                reason_path(path).unlink(missing_ok=True)
            except OSError as e:
                log.warning("сессия %s из failed не вернулась (%s) — попробую "
                            "при следующем запуске", path.name, type(e).__name__)
        if back:
            log.info("из failed вернулись в очередь (отказ доступа): %d", back)
        if unknown:
            log.warning("в failed без сохранённой причины: %d сессий — оставлены "
                        "на месте", unknown)
        return back, unknown


def _is_code(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _write_reason(path: Path, reason: dict[str, Any]) -> None:
    target = reason_path(path)
    data = json.dumps(reason, ensure_ascii=False).encode("utf-8")
    try:
        write_atomic(target, data, target.with_name(target.name + ".tmp"))
    except OSError as e:
        # Без причины файл просто останется в failed/ — как до VOI-10.
        log.warning("причина отказа для %s не записалась: %s", path.name, e)


def _read_reason(path: Path) -> dict[str, Any] | None:
    try:
        reason = json.loads(reason_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return reason if isinstance(reason, dict) else None

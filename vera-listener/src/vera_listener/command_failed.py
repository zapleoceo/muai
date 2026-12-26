"""Отложенные поручения: commands-failed/, недельная уборка и строки меню.

Часть `CommandOutbox` (см. command_outbox.py): каталоги, клипы и паузы
заводит его `__init__`, здесь — что уезжает в commands-failed/, сколько там
лежит и что об этом видно в меню слушателя.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from vera_listener.command_audio_outbox import CLIP_KEEP_S, AudioUploads
from vera_listener.disk_queue import RetrySchedule, free_name
from vera_listener.gateway_http import http_code, reply_kind

log = logging.getLogger("listener.command_outbox")

#: Сколько хранить отложенные поручения. Нужны они для разбора, а не для
#: отправки; неделя покрывает «заметил в понедельник, что было в пятницу».
FAILED_KEEP_S = 7 * 24 * 3600.0

#: (имя, текст или None) — строка в меню слушателя (`Status.note_problem`).
Notice = Callable[[str, str | None], None]

#: Имя строки в меню: шлюз отверг поручение как негодное тело.
REJECTED_NOTICE = "commands_rejected"
#: Имя строки в меню: в commands-failed лежат повреждённые файлы.
BROKEN_NOTICE = "commands_broken"

#: Повреждённый файл переименовывается, поэтому недельная уборка его не удаляет.
BROKEN_SUFFIX = ".broken"


class FailedCommands:
    """`prune_failed`, `_park` и строки меню очереди поручений."""

    failed_dir: Path
    audio: AudioUploads
    retry: RetrySchedule
    notice: Notice | None
    rejected: int

    def prune_failed(self) -> int:
        now = time.time()
        removed = 0
        for path in [*self.failed_dir.glob("*.json"), *self.failed_dir.glob("*.wav")]:
            keep_s = CLIP_KEEP_S if path.suffix == ".wav" else FAILED_KEEP_S
            if path.stat().st_mtime <= now - keep_s:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def _park(self, path: Path, reason: str, suffix: str = "") -> None:
        log.warning("поручение %s отложено в commands-failed: %s", path.stem,
                    reply_kind(reason))
        log.debug("поручение %s: причина %s", path.stem, reason)
        target = self.failed_dir / path.name
        if suffix:
            target = free_name(self.failed_dir, path.name + suffix)
        os.replace(path, target)
        self.retry.forget(path.stem)
        self.audio.park(path.stem, "поручение отложено")

    def _note_broken(self) -> None:
        """Число берётся с диска: строка видна и после перезапуска, пока файлы не разобраны."""
        if self.notice is None:
            return
        count = sum(1 for _ in self.failed_dir.glob(f"*{BROKEN_SUFFIX}"))
        self.notice(BROKEN_NOTICE, f"повреждённых файлов поручений: {count}, "
                                   "они в commands-failed" if count else None)

    def _note_rejected(self, info: str) -> None:
        """Строка в меню слушателя. Только число и код: тело ответа цитирует
        присланное поле, а в журнал владелец не заглядывает."""
        self.rejected += 1
        if self.notice is not None:
            self.notice(REJECTED_NOTICE,
                        f"сервер не принял поручений: {self.rejected} "
                        f"(HTTP {http_code(info)}), они в commands-failed")

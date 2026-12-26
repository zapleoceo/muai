"""Очередь сессий на диске. Переживает падение процесса и отсутствие сети.

Реплики дописываются в open/<id>.jsonl по мере распознавания, а не копятся в
памяти: часовой созвон иначе жил бы одним куском в RAM и терялся целиком при
падении. На закрытии сессии файл атомарно переезжает в ready/, откуда его
забирает отправщик. Формат файла — `session_file.py`, отложенные в failed/ —
`outbox_failed.py`.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from vera_listener.disk_queue import BrokenQueueFile, free_name
from vera_listener.outbox_failed import FailedSessions
from vera_listener.session_file import load_payload, read_header

log = logging.getLogger("listener.outbox")


class Outbox(FailedSessions):
    def __init__(self, queue_dir: Path):
        self.open_dir = queue_dir / "open"
        self.ready_dir = queue_dir / "ready"
        self.failed_dir = queue_dir / "failed"
        for path in (self.open_dir, self.ready_dir, self.failed_dir):
            path.mkdir(parents=True, exist_ok=True)
        #: Файлы, которые завела ЭТА очередь и ещё не закрыла. Подбор их не
        #: трогает — см. `recover`. Владение считает сама очередь, а не
        #: вызывающий: у него сессия обнуляется в момент закрытия, а файл живёт
        #: ещё минуты, пока поток распознавания добирается до задачи.
        self._mine: set[Path] = set()

    def start(self, session_id: str, started_at: str, *, app: str | None,
              window_title: str | None, device_hint: str | None,
              meeting_id: str | None = None, part: int = 1) -> Path:
        path = self.open_dir / f"{session_id}.jsonl"
        self._write_line(path, {
            "kind": "header", "started_at": started_at, "app": app,
            "window_title": window_title, "device_hint": device_hint,
            # Части одной длинной встречи несут общий meeting_id: предохранитель
            # по длительности режет разговор, а связь между половинами должна
            # остаться — иначе в мозге это два независимых события. Первая часть
            # называет встречу собой.
            "meeting_id": meeting_id or session_id, "part": part,
        }, mode="w")
        self._mine.add(path)
        return path

    def append(self, path: Path, at: float, stream: str, text: str) -> None:
        text = text.strip()
        if not text:
            return
        self._write_line(path, {"kind": "u", "at": round(at, 2),
                                "stream": stream, "text": text})

    def finish(self, path: Path, ended_at: str,
               utterances: list[dict[str, Any]] | None = None) -> Path:
        """Закрыть сессию и перевести в ready/. Список реплик — если чистили эхо."""
        if utterances is not None:
            self._rewrite(path, utterances)
        self._write_line(path, {"kind": "footer", "ended_at": ended_at})
        target = self.ready_dir / path.name
        os.replace(path, target)
        self._mine.discard(path)
        return target

    def _rewrite(self, path: Path, utterances: list[dict[str, Any]]) -> None:
        header = read_header(path)
        if header is None:
            return
        # Текстовый режим, как у `_write_line`: на Windows строки кончаются
        # одинаково во всём файле.
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(header, ensure_ascii=False) + "\n")
            for utt in utterances:
                fh.write(json.dumps({"kind": "u", **utt}, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def ready(self) -> list[Path]:
        return sorted(self.ready_dir.glob("*.jsonl"))

    def drop(self, path: Path) -> None:
        path.unlink(missing_ok=True)

    def recover(self, max_age_s: float = 60.0) -> list[Path]:
        """Недописанные сессии — в очередь, а не в мусор.

        Порог был час, и это оставляло мусор навсегда: файлы моложе часа
        пропускались, второго прохода не было, и они копились — 2026-08-27 в
        open/ лежало пять брошенных сессий возрастом от восьми минут.

        Минута осталась как защита от гонки с только что умершим процессом,
        который мог не докончить строку. Но 17.09 она подвела ровно тем же
        способом: слушатель перезапустили ПОСРЕДИ разговора, файл писался до
        последней секунды, при старте оказался моложе минуты — и был пропущен.
        Второго захода не было, и 1281 реплика часового созвона осталась лежать
        в open/ до следующего перезапуска. Поэтому `recover` зовётся теперь и
        из цикла отправки, а не только при старте.

        Свои незакрытые файлы (`_mine`) не трогаются ни при каком возрасте.
        Сначала защита опиралась на «текущую сессию» вызывающего — и этого
        оказалось мало: в `Listener._finish` сессия обнуляется СРАЗУ, а задача
        на закрытие уходит в очередь потока распознавания и висит там минутами,
        пока разбираются накопленные куски. В это окно защиты не было.

        Вживую 17.09: на 118-минутном созвоне подбор забрал живой файл за
        43 секунды до закрытия. Запись ушла на сервер сырой — без пометок эха и
        без имён говорящих (0 из 3787), а `_finish` уже не нашёл файла. Поэтому
        владение считает сама очередь: от `start` до `finish`, независимо от
        того, что думает о своей сессии вызывающий.

        Повреждённый файл (не UTF-8, не объект, заголовок без `started_at`)
        уезжает в failed/ с причиной, а не удаляется и не роняет подбор. Любая
        другая ошибка файла оставляет его на месте до следующего захода.
        """
        moved: list[Path] = []
        now = time.time()
        for path in sorted(self.open_dir.glob("*.jsonl")):
            if path in self._mine:
                continue
            try:
                target = self._recover_one(path, now, max_age_s)
            except Exception as e:                          # noqa: BLE001
                log.warning("open/%s не подобран (%s) — оставлен на месте",
                            path.name, type(e).__name__)
                continue
            if target is not None:
                moved.append(target)
        if moved:
            log.info("подобрано после падения: %d сессий", len(moved))
        return moved

    def _recover_one(self, path: Path, now: float, max_age_s: float) -> Path | None:
        if now - path.stat().st_mtime < max_age_s:
            return None
        try:
            payload = load_payload(path)
        except BrokenQueueFile as e:
            self.park(path, f"файл повреждён ({e})")
            return None
        if payload is None or not payload.get("utterances"):
            path.unlink(missing_ok=True)
            return None
        target = free_name(self.ready_dir, path.name)
        os.replace(path, target)
        return target

    @staticmethod
    def _write_line(path: Path, obj: dict[str, Any], mode: str = "a") -> None:
        with path.open(mode, encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

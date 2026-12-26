"""Очередь голосовых поручений на диске и их отправка на сервер.

Отдельно от очереди сессий по двум причинам. Сессия уходит раз в полминуты
и может подождать; поручение ждёт владелец, поэтому отправщик просыпается
сразу, как только оно легло в очередь. И сессия огромна, а поручение — строка:
заслонять одно другим незачем.

Поручение пишется на диск ДО первой попытки отправки: потеря команды хуже
задержки, а процесс могут закрыть в любую секунду. Сбой сети — файл лежит и
уходит следующей попыткой, в том числе после перезапуска слушателя.

Пауза у каждого поручения своя (`disk_queue.RetrySchedule`): одно со
стабильной ошибкой не держит очередь, остальные уходят мимо него. Отложенные
в commands-failed/ — `command_failed.py`, клипы — `command_audio_outbox.py`.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vera_listener.command_audio_outbox import AudioUploads, Upload
from vera_listener.command_failed import BROKEN_SUFFIX, FailedCommands, Notice
from vera_listener.device import command_proof
from vera_listener.disk_queue import (
    BrokenQueueFile,
    RetrySchedule,
    read_object,
    write_atomic,
)
from vera_listener.gateway_http import Auth, is_poison, post_json, put_bytes, reply_kind

log = logging.getLogger("listener.command_outbox")

#: Пауза между попытками при сбое сети: быстро вначале — владелец ждёт ответа
#: во время звонка, — и не чаще раза в минуту, если сеть лежит долго.
RETRY_FIRST_S = 2.0
RETRY_MAX_S = 60.0

Post = Callable[[dict[str, Any]], tuple[bool, bool, str]]

#: Файл, изменённый только что, может ещё дописываться: ждём, а не откладываем.
SETTLE_S = 60.0


class CommandOutbox(FailedCommands):
    def __init__(self, queue_dir: Path, post: Post, *, upload: Upload | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 notice: Notice | None = None):
        self.ready_dir = queue_dir / "commands"
        self.failed_dir = queue_dir / "commands-failed"
        for path in (self.ready_dir, self.failed_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.post = post
        self.clock = clock
        self.notice = notice
        #: Поручений, отвергнутых шлюзом как негодное тело, с запуска.
        self.rejected = 0
        self.backoff_s = 0.0
        #: Паузы поручений; ключ — id поручения (имя файла без `.json`).
        self.retry = RetrySchedule(RETRY_FIRST_S, RETRY_MAX_S)
        self._wake = threading.Event()
        #: id → когда поставлено, для лога «очередь→сервер».
        self._queued: dict[str, float] = {}
        self.audio = AudioUploads(self.ready_dir, self.failed_dir, upload, clock,
                                  first_s=RETRY_FIRST_S, max_s=RETRY_MAX_S)
        self.audio.recover()

    def put(self, command: dict[str, Any], wav: bytes | None = None) -> Path:
        """Клип — до поручения: к первой отправке он уже должен лежать на диске."""
        if wav is not None and not self.audio.write(command["command_id"], wav):
            command = {k: v for k, v in command.items() if k != "audio"}
        path = self.ready_dir / f"{command['command_id']}.json"
        data = json.dumps(command, ensure_ascii=False).encode("utf-8")
        write_atomic(path, data, path.with_suffix(".tmp"))
        self._queued[command["command_id"]] = self.clock()
        self._wake.set()
        return path

    def ready(self) -> list[Path]:
        return sorted(self.ready_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)

    def flush(self) -> int:
        """Отправить всё, чему подошёл срок. → сколько осталось."""
        now = self.clock()
        self.audio.prune_expired()
        for path in self.ready():
            if self.retry.waiting(path.stem, now):
                continue
            try:
                self._send_one(path, now)
            except Exception as e:                          # noqa: BLE001
                # Занятый или ещё не дописанный файл ждёт своей паузы, остальные идут.
                self._pause(path, now, type(e).__name__)
        self._note_broken()
        audio_dues = self.audio.flush(now)
        self.prune_failed()
        left = self.ready()
        waits = [self.retry.due(p.stem, default=now) - now for p in left]
        waits += [due - now for due in audio_dues]
        self.backoff_s = max(0.0, min(waits)) if waits else 0.0
        return len(left)

    def _send_one(self, path: Path, now: float) -> None:
        """Файл удаляется только после 200 на поручение (или метки клипа)."""
        if self.audio.marker(path.stem).exists():
            # Процесс успел подтвердить POST на диске, но не удалить JSON.
            # Догружаем только WAV, даже если сервер временно недоступен.
            path.unlink(missing_ok=True)
            self.retry.forget(path.stem)
            self._queued.pop(path.stem, None)
            return
        try:
            command = read_object(path)
        except BrokenQueueFile as e:
            # abs: часы файловой системы могут чуть опережать наши.
            if abs(time.time() - path.stat().st_mtime) < SETTLE_S:
                raise
            self._park(path, f"файл повреждён ({e})", BROKEN_SUFFIX)
            return
        if "audio" in command and not self.audio.available(path.stem):
            command.pop("audio")
        ok, _retryable, info = self.post(command)
        if ok:
            if "audio" in command:
                self.audio.delivered(path.stem)
            path.unlink(missing_ok=True)
            self.retry.forget(path.stem)
            queued = self._queued.pop(path.stem, None)
            log.info("поручение %s доставлено на сервер (очередь→сервер %s)",
                     path.stem, "?" if queued is None
                     else f"{(self.clock() - queued) * 1000:.0f} мс")
            return
        if is_poison(info):
            self._park(path, info)
            self._note_rejected(info)
            return
        self._pause(path, now, reply_kind(info))
        log.debug("поручение %s: ответ сервера %s", path.stem, info)

    def _pause(self, path: Path, now: float, kind: str) -> None:
        """Пауза от начала прохода (`now`), а не от момента сбоя, как у сессий."""
        delay = self.retry.pause(path.stem, now)
        log.warning("поручение %s не ушло (%s) — повторю через %.0fс",
                    path.stem, kind, delay)

    def run(self, stop: threading.Event) -> None:
        """Цикл потока `commands`. Будит его новое поручение (`put`) или срок
        паузы; `stop` проверяется только после пробуждения."""
        while not stop.is_set():
            self._wake.clear()
            try:
                self.flush()
            except Exception as e:                          # noqa: BLE001
                # Поток отправки не имеет права умереть: иначе поручения
                # копились бы на диске молча до перезапуска.
                log.exception("отправка поручений споткнулась: %s", e)
                self.backoff_s = RETRY_MAX_S
            self._wake.wait(self.backoff_s or RETRY_MAX_S)


def gateway_post(gateway_url: str, auth: Auth, root: Path) -> Post:
    """Каждая попытка подписывается заново: сервер принимает только свежую подпись."""
    url = f"{gateway_url}/v1/voice/command"
    return lambda command: post_json(url, auth, command,
                                     proof=lambda body: command_proof(root, body))


def gateway_upload(gateway_url: str, token: str) -> Upload:
    return lambda command_id, wav: put_bytes(
        f"{gateway_url}/v1/voice/command/{command_id}/audio", token, wav,
        "audio/wav")

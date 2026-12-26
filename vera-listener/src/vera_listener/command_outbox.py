"""Очередь голосовых поручений на диске и их отправка на сервер.

Отдельно от очереди сессий по двум причинам. Сессия уходит раз в полминуты
и может подождать; поручение ждёт владелец, поэтому отправщик просыпается
сразу, как только оно легло в очередь. И сессия огромна, а поручение — строка:
заслонять одно другим незачем.

Поручение пишется на диск ДО первой попытки отправки: потеря команды хуже
задержки, а процесс могут закрыть в любую секунду. Сбой сети — файл лежит и
уходит следующей попыткой, в том числе после перезапуска слушателя.

Пауза у каждого поручения своя: одно со стабильной ошибкой не держит очередь,
остальные уходят мимо него.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vera_listener.command_audio_outbox import CLIP_KEEP_S, AudioUploads, Upload
from vera_listener.device import command_proof
from vera_listener.outbox import BrokenQueueFile, _free_name
from vera_listener.sender import (
    Auth,
    http_code,
    is_poison,
    post_json,
    put_bytes,
    reply_kind,
)

log = logging.getLogger("listener.command_outbox")

#: Пауза между попытками при сбое сети: быстро вначале — владелец ждёт ответа
#: во время звонка, — и не чаще раза в минуту, если сеть лежит долго.
RETRY_FIRST_S = 2.0
RETRY_MAX_S = 60.0

#: Сколько хранить отложенные поручения. Нужны они для разбора, а не для
#: отправки; неделя покрывает «заметил в понедельник, что было в пятницу».
FAILED_KEEP_S = 7 * 24 * 3600.0

Post = Callable[[dict[str, Any]], tuple[bool, bool, str]]
#: (имя, текст или None) — строка в меню слушателя (`Status.note_problem`).
Notice = Callable[[str, str | None], None]

#: Имя строки в меню: шлюз отверг поручение как негодное тело.
REJECTED_NOTICE = "commands_rejected"
#: Имя строки в меню: в commands-failed лежат повреждённые файлы.
BROKEN_NOTICE = "commands_broken"

#: Повреждённый файл переименовывается, поэтому недельная уборка его не удаляет.
BROKEN_SUFFIX = ".broken"
#: Файл, изменённый только что, может ещё дописываться: ждём, а не откладываем.
SETTLE_S = 60.0


class CommandOutbox:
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
        #: id поручения → (когда можно снова, текущая пауза).
        self._retry: dict[str, tuple[float, float]] = {}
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
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(command, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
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
            due, _ = self._retry.get(path.stem, (0.0, 0.0))
            if due > now:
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
        waits = [self._retry.get(p.stem, (now, 0.0))[0] - now for p in left]
        waits += [due - now for due in audio_dues]
        self.backoff_s = max(0.0, min(waits)) if waits else 0.0
        return len(left)

    def _send_one(self, path: Path, now: float) -> None:
        if self.audio.marker(path.stem).exists():
            # Процесс успел подтвердить POST на диске, но не удалить JSON.
            # Догружаем только WAV, даже если сервер временно недоступен.
            path.unlink(missing_ok=True)
            self._retry.pop(path.stem, None)
            self._queued.pop(path.stem, None)
            return
        try:
            command = _load(path)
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
            self._retry.pop(path.stem, None)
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
        _, delay = self._retry.get(path.stem, (0.0, 0.0))
        delay = min(max(RETRY_FIRST_S, delay * 2), RETRY_MAX_S)
        self._retry[path.stem] = (now + delay, delay)
        log.warning("поручение %s не ушло (%s) — повторю через %.0fс",
                    path.stem, kind, delay)

    def prune_failed(self) -> int:
        now = time.time()
        removed = 0
        for path in [*self.failed_dir.glob("*.json"), *self.failed_dir.glob("*.wav")]:
            keep_s = CLIP_KEEP_S if path.suffix == ".wav" else FAILED_KEEP_S
            if path.stat().st_mtime <= now - keep_s:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def run(self, stop: threading.Event) -> None:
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

    def _park(self, path: Path, reason: str, suffix: str = "") -> None:
        log.warning("поручение %s отложено в commands-failed: %s", path.stem,
                    reply_kind(reason))
        log.debug("поручение %s: причина %s", path.stem, reason)
        target = self.failed_dir / path.name
        if suffix:
            target = _free_name(self.failed_dir, path.name + suffix)
        os.replace(path, target)
        self._retry.pop(path.stem, None)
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


def _load(path: Path) -> dict[str, Any]:
    """Поручение из файла. Пустой, оборванный, не UTF-8 или не объект — `BrokenQueueFile`."""
    try:
        command = json.loads(path.read_bytes().decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise BrokenQueueFile(type(e).__name__) from e
    if not isinstance(command, dict):
        raise BrokenQueueFile("не объект")
    return command


def gateway_post(gateway_url: str, auth: Auth, root: Path) -> Post:
    """Каждая попытка подписывается заново: сервер принимает только свежую подпись."""
    url = f"{gateway_url}/v1/voice/command"
    return lambda command: post_json(url, auth, command,
                                     proof=lambda body: command_proof(root, body))


def gateway_upload(gateway_url: str, token: str) -> Upload:
    return lambda command_id, wav: put_bytes(
        f"{gateway_url}/v1/voice/command/{command_id}/audio", token, wav,
        "audio/wav")

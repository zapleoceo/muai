"""Клипы поручений на диске и их догрузка после того, как поручение принято.

Порядок по контракту с сервером: клип пишется рядом с поручением
(`<id>.wav`, fsync) ДО первой отправки поручения, а грузится только после
200 на само поручение — раньше серверу не с чем его сверить.

Состояние «поручение доставлено, клип ещё нет» — файл-метка
`<id>.audio-pending`. Она ставится до того, как удаляется `<id>.json`,
поэтому перезапуск в любой момент оставляет либо поручение к повтору, либо
метку к догрузке, и клип не теряется. `<id>.wav` без поручения и без метки —
обрыв между записью клипа и поручения: самого поручения нет, клип некуда
слать, и при старте он удаляется.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("listener.command_audio")

#: → (успех, годное ли тело, пояснение) — как у `sender.post_json`.
Upload = Callable[[str, bytes], tuple[bool, bool, str]]

#: Клип не примут и при повторе: не тот формат, размер или sha256 разошёлся
#: с объявленным в поручении; 410 — клип уже удалён на сервере (владельцем или
#: по сроку) и заново не пишется. 404 сюда НЕ входит: поручение могло ещё не
#: стать видимым на сервере; 401/503 — тоже: токен чинится на сервере.
POISON_CODES = frozenset({400, 409, 410, 413, 422})

PENDING = ".audio-pending"
# Same lifetime as Office attachments, measured from the original local write.
CLIP_KEEP_S = 24 * 3600


class AudioUploads:
    def __init__(self, ready_dir: Path, failed_dir: Path, upload: Upload | None,
                 clock: Callable[[], float], *, first_s: float, max_s: float):
        self.ready_dir = ready_dir
        self.failed_dir = failed_dir
        self.upload = upload
        self.clock = clock
        self.first_s = first_s
        self.max_s = max_s
        #: id поручения → (когда можно снова, текущая пауза).
        self._retry: dict[str, tuple[float, float]] = {}

    def wav(self, command_id: str) -> Path:
        return self.ready_dir / f"{command_id}.wav"

    def marker(self, command_id: str) -> Path:
        return self.ready_dir / f"{command_id}{PENDING}"

    def write(self, command_id: str, wav: bytes) -> bool:
        part = self.ready_dir / f"{command_id}.wav.part"
        try:
            _write_synced(part, wav)
            os.replace(part, self.wav(command_id))
        except OSError as e:
            log.warning("клип поручения %s не записался (%s) — уходит без аудио",
                        command_id, type(e).__name__)
            part.unlink(missing_ok=True)
            return False
        return True

    def delivered(self, command_id: str) -> None:
        """Поручение принято сервером — клип становится в очередь догрузки."""
        if not self.wav(command_id).exists():
            return
        if self.upload is None:
            self.wav(command_id).unlink(missing_ok=True)
            return
        _write_synced(self.marker(command_id), b"")

    def park(self, command_id: str, reason: str) -> None:
        wav = self.wav(command_id)
        if wav.exists():
            log.warning("клип поручения %s отложен в commands-failed: %s",
                        command_id, reason)
            os.replace(wav, self.failed_dir / wav.name)
        self.marker(command_id).unlink(missing_ok=True)
        self._retry.pop(command_id, None)

    def available(self, command_id: str) -> bool:
        """Expiry also blocks transmission when Windows won't unlink a locked WAV."""
        wav = self.wav(command_id)
        try:
            if wav.stat().st_mtime > time.time() - CLIP_KEEP_S:
                return True
            wav.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("клип %s недоступен (%s)", command_id, type(exc).__name__)
        return False

    def prune_expired(self) -> None:
        for wav in self.ready_dir.glob("*.wav"):
            self.available(wav.stem)

    def recover(self) -> None:
        for part in self.ready_dir.glob("*.wav.part"):
            part.unlink(missing_ok=True)
        for wav in self.ready_dir.glob("*.wav"):
            command_id = wav.stem
            if not self.available(command_id):
                continue
            if not ((self.ready_dir / f"{command_id}.json").exists()
                    or self.marker(command_id).exists()):
                log.warning("клип %s без поручения — удаляю", command_id)
                wav.unlink(missing_ok=True)

    def flush(self, now: float) -> list[float]:
        """Догрузить клипы, которым подошёл срок. → сроки оставшихся."""
        dues: list[float] = []
        for marker in sorted(self.ready_dir.glob(f"*{PENDING}")):
            command_id = marker.name[:-len(PENDING)]
            # Keep proof of POST until the corresponding JSON has been removed.
            if (self.ready_dir / f"{command_id}.json").exists():
                continue
            if not self.wav(command_id).exists():
                marker.unlink(missing_ok=True)
                self._retry.pop(command_id, None)
                continue
            if self.upload is None:
                continue
            due, _ = self._retry.get(command_id, (0.0, 0.0))
            if due <= now:
                self._upload_one(command_id, now)
            if marker.exists():
                dues.append(self._retry.get(command_id, (now, 0.0))[0])
        return dues

    def _upload_one(self, command_id: str, now: float) -> None:
        if not self.available(command_id):
            self._retry_later(command_id, now, "unavailable")
            return
        try:
            body = self.wav(command_id).read_bytes()
        except FileNotFoundError as e:
            log.warning("клип поручения %s пропал с диска (%s) — догружать нечего",
                        command_id, type(e).__name__)
            self.marker(command_id).unlink(missing_ok=True)
            self._retry.pop(command_id, None)
            return
        except OSError as e:
            # Временная блокировка файла не означает, что клипа уже нет.
            # Без метки recover() удалит ещё не доставленный WAV при перезапуске.
            self._retry_later(command_id, now, type(e).__name__)
            return
        if self.upload is None:
            return
        ok, _retryable, info = self.upload(command_id, body)
        if ok:
            self.wav(command_id).unlink(missing_ok=True)
            self.marker(command_id).unlink(missing_ok=True)
            self._retry.pop(command_id, None)
            log.info("клип поручения %s загружен (%d байт)", command_id, len(body))
            return
        kind = info.split(":", 1)[0]
        if _code(kind) in POISON_CODES:
            self.park(command_id, kind)
            return
        self._retry_later(command_id, now, kind)

    def _retry_later(self, command_id: str, now: float, kind: str) -> None:
        _, delay = self._retry.get(command_id, (0.0, 0.0))
        delay = min(max(self.first_s, delay * 2), self.max_s)
        self._retry[command_id] = (now + delay, delay)
        log.warning("клип поручения %s не ушёл (%s) — повторю через %.0fс",
                    command_id, kind, delay)


def _write_synced(path: Path, data: bytes) -> None:
    with path.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _code(kind: str) -> int | None:
    if kind.startswith("HTTP "):
        try:
            return int(kind[5:])
        except ValueError:
            return None
    return None

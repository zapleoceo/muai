"""Поток распознавания: куски речи → реплики, закрытие сессии → файл в очередь.

Часть `Listener` (см. app.py). Поток `stt` разбирает очередь `jobs` до метки
`lifecycle.STOP_JOB`; задания кладут запись (`recording.py`) и `stop()`.
"""
from __future__ import annotations

import logging
import queue
from pathlib import Path
from typing import Any

from vera_listener import ptt
from vera_listener.capture import SYSTEM
from vera_listener.dedup import mark_echo
from vera_listener.disk_queue import BrokenQueueFile
from vera_listener.gate import judge
from vera_listener.hold import BYTES_PER_S
from vera_listener.lifecycle import STOP_JOB
from vera_listener.session_file import load_payload
from vera_listener.speakers import SpeakerSession
from vera_listener.transcriber import pcm_to_float, slice_seconds

log = logging.getLogger("listener")


class Recognition:
    """Задания очереди `jobs`: `chunk` — распознать кусок, `close` — закрыть."""

    def _transcribe_into(self, path: Path, track: str, offset: float, pcm: bytes,
                         speakers: SpeakerSession | None) -> None:
        """Распознать кусок, дописать реплики и снять отпечатки голосов.

        Отпечатки только с дорожки приложения: на микрофоне владелец, его
        опознавать незачем, а эхо из динамиков и так помечено отдельно.
        """
        # `is not None`, а НЕ `if speakers`: у сессии опознания есть
        # `__len__`, и пустая — та, что только началась, — ложна по
        # истинности. С проверкой на истинность отпечатки не снимались бы
        # НИКОГДА: первый же кусок видит пустую сессию и пропускает её,
        # а непустой она без него не станет. Поймано сквозным тестом.
        activity = self._session_activity.get(path)
        if activity is not None:
            activity.tracks[track].asr_attempts += 1
        audio = (pcm_to_float(pcm)
                 if speakers is not None and track == SYSTEM else None)
        watch = self._watches.get(path)
        heard: list[tuple[float, str]] = []
        for segment in self.transcriber.transcribe(pcm, track=track):
            # Тем же условием, что и в `outbox.append`: пустую реплику очередь
            # молча не пишет, и снятый с неё отпечаток остался бы висячим —
            # реплики под него нет, а в кластеризации он участвует и способен
            # занять слот говорящего тишиной. Нашло ревью.
            if not segment.text.strip():
                continue
            if activity is not None:
                activity.tracks[track].asr_segments += 1
            self.outbox.append(path, offset + segment.at, track, segment.text)
            heard.append((offset + segment.at, segment.text))
            if watch is not None:
                watch.on_segment(track, offset + segment.at, offset + segment.end,
                                 segment.text)
            if audio is not None and speakers is not None:
                speakers.observe(
                    offset + segment.at,
                    slice_seconds(audio, segment.at, segment.end))
        if watch is not None and track == SYSTEM:
            watch.system.transcribed(offset, offset + len(pcm) / BYTES_PER_S, heard)
            watch.tick()
        elif watch is not None:
            watch.chunk_done(track, offset + len(pcm) / BYTES_PER_S)

    def _work(self) -> None:
        """До метки `STOP_JOB`, а не до `_stop`: всё, что легло в очередь до
        метки, — в том числе хвост последней сессии — будет разобрано."""
        while True:
            try:
                job = self.jobs.get(timeout=1.0)
            except queue.Empty:
                self._tick_watches()
                continue
            if job is STOP_JOB:
                return
            try:
                self._run_job(job)
            except Exception as e:
                log.exception("обработка сессии сорвалась: %s", e)

    def _run_job(self, job: tuple) -> None:
        kind = job[0]
        if kind == "ptt":
            if not self.status.pause.active():
                ptt.deliver(job[1], self.transcriber, self.commands)
            return
        if kind == "chunk":
            _, path, track, offset, pcm, speakers = job
            self._transcribe_into(path, track, offset, pcm, speakers)
            return
        try:
            self._close_session(job)
        finally:
            # Упало закрытие — слежение за фразой всё равно снимается: иначе
            # оно висело бы до конца жизни процесса, а `_tick_watches` гонял
            # бы его вечно.
            self._close_watch(job[1])
            self._session_activity.pop(job[1], None)

    def _close_session(self, job: tuple) -> None:
        _, path, closed, speech_s, ended_wall, held, held_lost_s, speakers = job
        verdict = judge(speech_s, app=closed.session.app,
                        allow=self.config.allow_apps,
                        browsers=self.config.browser_apps,
                        deny=self.config.deny_apps,
                        min_speech_s=self.config.min_speech_s,
                        monologue_speech_s=self.config.monologue_speech_s)
        if not verdict.keep:
            held_s = sum(len(pcm) for _at, pcm in held) / BYTES_PER_S
            log.info("разговор отброшен (%s, %s), не распознавали %.0fс системного",
                     verdict.reason, closed.reason, held_s)
            self.status.note_dropped()
            # Поручение не зависит от того, попадёт ли разговор в мозг: владелец
            # мог сказать фразу и в коротком монологе, который ворота отбросят.
            watch = self._close_watch(path)
            self._log_diagnostics(path, watch, verdict.reason)
            self.outbox.drop(path)
            return
        # Сессию берём — теперь придержанный системный звук стоит распознать.
        if held_lost_s:
            log.warning("придержанного звука не хватило памяти: забыто %.0fс",
                        held_lost_s)
        for offset, pcm in held:
            self._transcribe_into(path, SYSTEM, offset, pcm, speakers)
        watch = self._close_watch(path)
        self._log_diagnostics(path, watch, verdict.reason)
        try:
            payload = load_payload(path)
        except BrokenQueueFile as e:
            # Повреждённый файл не удаляется: в failed/ с причиной, для разбора.
            self.outbox.park(path, f"файл повреждён ({e})")
            return
        if payload is None:
            self.outbox.drop(path)
            return
        # По времени, а не по порядку дописывания: придержанное уехало в файл
        # позже реплик микрофона, а осмысление ждёт хронологию.
        in_order = sorted(payload["utterances"], key=lambda u: u.get("at", 0.0))
        # Помечаем эхо, но отправляем ВСЁ: в микрофонный кусок попадает и голос
        # из динамиков, и слова владельца. Что выбросить — решает сервер, и
        # только для осмысления; дословная стенограмма хранит всё.
        utterances: list[dict[str, Any]] = mark_echo(in_order)
        echoes = sum(1 for u in utterances if u.get("echo"))
        named = self._name_speakers(utterances, closed, speakers)
        self.outbox.finish(path, ended_wall.isoformat(), utterances=utterances)
        log.info("разговор сохранён: %s, реплик %d (из них эхо %d, с именем %d) (%s)",
                 closed.reason, len(utterances), echoes, named, verdict.reason)

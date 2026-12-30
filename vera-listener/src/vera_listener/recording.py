"""Запись разговора: открыть сессию, копить дорожки, резать куски, закрыть.

Часть `Listener` (см. app.py). Всё здесь зовёт главный цикл (`pump.py`) и
`stop()`; распознавание получает куски через очередь `jobs`.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from vera_listener.capture import MIC, SYSTEM, Frame
from vera_listener.commands import CommandWatch
from vera_listener.diagnostics import CaptureActivity
from vera_listener.gate import system_audio_allowed
from vera_listener.recorder import PAUSE_FLUSH_S
from vera_listener.segmenter import Closed
from vera_listener.speakers import SpeakerSession
from vera_listener.status import IDLE, TALKING
from vera_listener.vad import FRAME_S

log = logging.getLogger("listener")


class SessionRecording:
    """Открытие, запись и закрытие текущей сессии."""

    def _ensure_open(self) -> None:
        session = self.segmenter.current
        if self.session is not None or session is None:
            return
        self._session_zero = self.recorders[MIC].session_start(session.started_at)
        self._session_wall = self._wall(self._session_zero)
        session_id = self._session_wall.strftime("s-%Y%m%dT%H%M%S")
        meeting_id, part = self._continues or (session_id, 1)
        self._continues = None
        self._meeting = (meeting_id, part)
        # Своя сессия опознания на каждый разговор: отпечатки одного
        # созвона не должны смешиваться с соседним.
        self._speakers = SpeakerSession(self._embedder, self.voiceprints,
                                        trim=self._trim,
                                        journal_dir=self._journal_dir)
        self.session = self.outbox.start(
            session_id, self._session_wall.isoformat(),
            app=session.app, window_title=session.window_title,
            device_hint=self.capture.device_hint,
            meeting_id=meeting_id, part=part,
        )
        self._session_activity[self.session] = CaptureActivity()
        if self.config.voice_commands:
            self._watches[self.session] = CommandWatch(
                session_id, self._session_wall,
                lambda command, zero=self._session_zero: self._deliver(command, zero),
                phrase=self.config.codeword, app=session.app,
                window_title=session.window_title,
                clock=lambda zero=self._session_zero: time.monotonic() - zero)
            self._replay_preroll(self._watches[self.session])
        self.status.set_state(TALKING)
        if part > 1:
            log.info("разговор продолжается, часть %d (%s)", part, meeting_id)
        else:
            log.info("разговор начался (%s / %s)", session.app or "?",
                     session.window_title or "?")

    def _record(self, frame: Frame, speech: bool) -> None:
        session = self.session
        activity = self._session_activity.get(session) if session is not None else None
        if activity is not None:
            activity.observe(frame.track, frame.at, speech)
        recorder = self.recorders[frame.track]
        recorder.add(frame.pcm, speech, frame.at)
        watch = self._watches.get(self.session) if self.session else None
        if watch is not None:
            watch.hear(frame.track, frame.at - self._session_zero, FRAME_S, speech)
        if recorder.ready():
            self._queue_chunk(frame.track, via_ready=True, carry=True)
        elif (frame.track == SYSTEM and watch is not None
              and watch.wants_system_text() and recorder.silence_s >= PAUSE_FLUSH_S):
            # Поручение ждёт распознанного системного звука, чтобы исключить
            # эхо, а обычный кусок набирается минуту речи. Отдаём накопленное
            # на ближайшей паузе — иначе ответ ждал бы конца чужого монолога.
            self._queue_chunk(SYSTEM)
        elif (frame.track == MIC and watch is not None
              and recorder.silence_s >= PAUSE_FLUSH_S):
            # Кодовую фразу видно только после распознавания, а обычный кусок
            # микрофона ждёт минуту речи — короткая просьба дожидалась бы
            # закрытия сессии (60 с тишины). Пока поручения включены, кусок
            # микрофона уходит на каждой паузе ≥2 с: фраза распознаётся через
            # секунды, а `chunk_done` закрывает поручение.
            self._queue_chunk(MIC, carry=True)
        if self._held and self._system_confirmed():
            self._flush_held()

    def _queue_chunk(self, track: str, *, via_ready: bool = False, carry: bool = False) -> None:
        """`via_ready` — вызов идёт следом за `ready()==True` (обычный ход).

        Без него зовёт `_finish()`: там флашится ХВОСТ на закрытии сессии
        независимо от `ready()`, и по низкой `silence_s` предохранитель
        распознался бы там ложно — обрывок сессии не проходил через него
        вовсе. Нашло на этом же шаге, ещё до коммита.
        """
        recorder = self.recorders[track]
        # До take(): он сбрасывает счётчики, а после уже не отличить, сработал
        # ли предохранитель по времени или обычная пауза. Событие редкое (пауза
        # короче 2с минутами) — стоит видеть в логе, не молчать о нём.
        #
        # Прямое ЗЕРКАЛО первого условия ready(), а не приближение через
        # «пауза короче 2с»: тот вариант давал ложный НЕГАТИВ, если
        # предохранитель срабатывал ровно в момент паузы ≥2с, но норма речи
        # ещё не набрана (редкая речь, растянутая на 5 минут через несколько
        # пауз чуть за 2с) — silence_s тогда уже большой, «пауза короче 2с»
        # не срабатывала, и предохранитель проходил незамеченным ровно в
        # том случае, ради которого лог и нужен. Нашло ревью.
        normal_flush = (recorder.speech_s >= recorder.chunk_speech_s
                        and recorder.silence_s >= PAUSE_FLUSH_S)
        forced = via_ready and not normal_flush
        taken = recorder.take(carry=carry)
        if not taken or self.session is None:
            return
        if forced:
            log.info("дорожка %s: кусок закрыт по предохранителю (%.0fс без "
                    "паузы ≥2с), не дожидаясь естественной остановки",
                    track, self.config.chunk_max_wall_s)
        started_at, pcm = taken
        offset = started_at - self._session_zero
        # Системный звук идёт в распознавание только когда ворота уже пропускают
        # эту сессию. Иначе — в копилку: ролик так не стоит ни такта, а созвон
        # ничего не теряет, потому что копилка уйдёт распознаваться, как только
        # заговорит микрофон (или сессию примут на закрытии).
        if track == SYSTEM and not self._system_confirmed():
            self._held.add(offset, pcm)
            return
        self.jobs.put(("chunk", self.session, track, offset, pcm, self._speakers))

    def _system_confirmed(self) -> bool:
        """Прошла ли сессия ворота настолько, что системный звук уже ценен."""
        session = self.segmenter.current
        if session is None:
            return False
        return system_audio_allowed(
            session.app, mic_speech_s=session.speech_s.get(MIC, 0.0),
            allow=self.config.allow_apps, browsers=self.config.browser_apps,
            deny=self.config.deny_apps)

    def _flush_held(self) -> None:
        """Микрофон заговорил — накопленное больше не под вопросом."""
        if self.session is None:
            return
        for offset, pcm in self._held.take():
            self.jobs.put(("chunk", self.session, SYSTEM, offset, pcm, self._speakers))

    def _finish(self, closed: Closed) -> None:
        if self.session is None:
            return
        speech_s = dict(closed.session.speech_s)
        for track in (MIC, SYSTEM):
            self._queue_chunk(track)
        self.jobs.put(("close", self.session, closed, speech_s,
                       self._wall(closed.ended_at), self._held.take(),
                       self._held.dropped_s, self._speakers))
        self._held.clear()
        # Разрез по предохранителю — не конец разговора: следующая сессия
        # продолжает ту же встречу. Тишина и смена приложения — конец.
        if closed.reason == "max_duration" and self._meeting is not None:
            meeting_id, part = self._meeting
            self._continues = (meeting_id, part + 1)
        else:
            self._continues = None
        self.session = None
        self._session_wall = None
        self._meeting = None
        self._speakers = None
        self.status.set_state(IDLE)

    def _wall(self, monotonic_at: float) -> datetime:
        return datetime.now().astimezone() - timedelta(
            seconds=max(0.0, time.monotonic() - monotonic_at))

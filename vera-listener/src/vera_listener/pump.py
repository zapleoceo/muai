"""Главный цикл слушателя: кадры захвата → VAD → нарезка на разговоры.

Часть `Listener` (см. app.py). Цикл живёт в главном потоке и должен быть
дешёвым: распознавание и отправка идут в своих потоках.
"""
from __future__ import annotations

import logging
import queue
import time

from vera_listener.capture import MIC, SYSTEM
from vera_listener.status import DEAF, IDLE
from vera_listener.vad import FRAME_S
from vera_listener.winctx import active_audio_app, foreground_window_title

log = logging.getLogger("listener")

CONTEXT_POLL_S = 2.0
#: сколько секунд без кадров считаем глухотой, а не переоткрытием устройства
DEAF_AFTER_TICKS = 3
CAPTURE_REPORT_S = 60.0


class FramePump:
    """`_pump` и то, что он делает на пустой очереди и на паузе."""

    def _pump(self) -> None:
        app: str | None = None
        title: str | None = None
        polled = 0.0
        mic = self.recorders[MIC]
        while not self._stop.is_set():
            try:
                frame = self.frames.get(timeout=1.0)
            except queue.Empty:
                if self.ptt:
                    self.ptt.cancel()
                self._tick_idle()
                continue
            if self.status.pause.active():
                if self.ptt:
                    self.ptt.cancel()
                self._hold_paused()
                continue
            if self._silent_ticks:
                self._silent_ticks = 0
                if self.segmenter.current is None:
                    self.status.set_state(IDLE)

            speech = self.detectors[frame.track].is_speech(frame.pcm)
            now = time.monotonic()
            self._capture_activity.observe(frame.track, now, speech, frame.pcm)
            self._report_capture(now)
            if self.ptt and self.ptt.consume(frame, speech, now):
                if frame.track == MIC and mic.wake_context:
                    self._queue_chunk(MIC)
                continue
            if frame.track == MIC and mic.interrupted(frame.at):
                self._queue_chunk(MIC)
            if frame.track == MIC and self.mic_ring is not None:
                self.mic_ring.push(frame.at, frame.pcm)
            # Спрашиваем «кто сейчас звучит», только когда ответ кому-то нужен.
            # Перебор звуковых сессий Windows стоит 28 мс процессора на вызов
            # (замер 04.09) — раз в две секунды это 1.4% ядра НЕПРЕРЫВНО, то
            # есть десятая часть всего расхода слушателя. В тишине без открытой
            # сессии контекст не читает никто: он нужен сегментатору, а тот
            # спрашивает его с первой же речевой рамки. К ней и опрашиваем —
            # `polled` к тому моменту давно просрочен, так что свежесть та же.
            if ((speech or self.segmenter.current is not None)
                    and now - polled >= CONTEXT_POLL_S):
                app, title, polled = active_audio_app(), foreground_window_title(), now

            closed = self.segmenter.feed(frame.at, frame.track, speech,
                                         app=app, window_title=title)
            if closed:
                self._finish(closed)
            if self.segmenter.current is not None:
                self._ensure_open()
                self._record(frame, speech)
            elif frame.track == MIC and mic.wake_context:
                mic.add(frame.pcm, False, frame.at)
            if frame.track == SYSTEM:
                self._preroll.observe(frame.at, FRAME_S, speech)

    def _hold_paused(self) -> None:
        """Пауза владельца: кадр отброшен до детектора речи, а открытый разговор
        закрыт тем, что успело записаться до паузы."""
        if self.segmenter.current is None:
            self.recorders[MIC].reset()
            return
        closed = self.segmenter.flush(time.monotonic())
        if closed:
            self._finish(closed)

    def _tick_idle(self) -> None:
        """Кадров нет (устройство переоткрывается) — но тишина всё равно течёт."""
        self._silent_ticks += 1
        if self.recorders[MIC].wake_context:
            self._queue_chunk(MIC)
        self._report_capture(time.monotonic())
        # Три пустых секунды подряд — это уже не «переоткрываю поток», а
        # глухота: чужая сессия Windows либо выдернули устройство. В трее это
        # красный, чтобы не выглядело работающим.
        if self._silent_ticks >= DEAF_AFTER_TICKS and self.segmenter.current is None:
            self.status.set_state(DEAF)
        closed = self.segmenter.feed(time.monotonic(), MIC, False)
        if closed:
            self._finish(closed)

    def _report_capture(self, now: float) -> None:
        if now < self._capture_report_at:
            return
        mic = self._capture_activity.tracks[MIC]
        system = self._capture_activity.tracks[SYSTEM]
        log.info("capture_health mic_frames=%d mic_vad=%d mic_age_s=%.1f "
                 "mic_peak_dbfs=%.1f mic_rms_dbfs=%.1f "
                 "system_frames=%d system_vad=%d system_age_s=%.1f "
                 "system_peak_dbfs=%.1f",
                 mic.frames, mic.vad_frames, mic.age(now), mic.peak_dbfs(),
                 mic.rms_dbfs(), system.frames, system.vad_frames, system.age(now),
                 system.peak_dbfs())
        self._capture_activity.reset_window()
        self._capture_report_at = now + CAPTURE_REPORT_S

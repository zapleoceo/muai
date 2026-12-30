"""Накопитель аудио одной дорожки между отправками в распознавание.

Для команд TinyASR оставляем короткий контекст по краям речи: внешний
VAD иногда замечает только громкую часть фразы после обращения.
"""
from __future__ import annotations

from collections import deque

from vera_listener.vad import FRAME_S

PAUSE_FLUSH_S = 2.0
LEAD_FRAMES = round(1.5 / FRAME_S)
TAIL_FRAMES = round(0.25 / FRAME_S)
MIC_GAP_S = 0.25

#: Предохранитель: без паузы ≥2с кусок не флашится вообще (условие `ready()`
#: требует и норму речи, И паузу). На быстром разговоре или монологе без
#: остановок пауза может не случиться минутами — проверено: 11 минут почти
#: непрерывной речи (паузы по 0.4с, короче PAUSE_FLUSH_S) не дают ни одного
#: срабатывания, буфер растёт без предела. Через это время документация
#: обещает «не теряет разговор целиком при падении» — обещание не выполнялось
#: бы для этого случая: до первого флаша ничего не лежит на диске.
#:
#: 5 минут — редко задевает обычную речь (пауза длиннее 2с случается почти
#: всегда), но не даёт куску расти неограниченно в патологическом случае.
CHUNK_MAX_WALL_S = 300.0


class TrackRecorder:
    def __init__(self, track: str, chunk_speech_s: float,
                 max_wall_s: float = CHUNK_MAX_WALL_S, *, wake_context: bool = False):
        self.track = track
        self.chunk_speech_s = chunk_speech_s
        self.max_wall_s = max_wall_s
        self.wake_context = wake_context
        self._lead: deque[tuple[float, bytes]] = deque(maxlen=LEAD_FRAMES)
        self._frames: list[bytes] = []
        self._offset: float = 0.0
        self._last_at: float = 0.0
        self._speech_s: float = 0.0
        self._quiet = 0

    def interrupted(self, at: float) -> bool:
        return (self.wake_context and bool(self._frames or self._lead)
                and not 0 <= at - self._last_at <= MIC_GAP_S)

    def session_start(self, at: float) -> float:
        """Отсчёт с первого сохранённого кадра, даже если первым заговорил system."""
        if self._lead and at - self._last_at > MIC_GAP_S:
            self.reset()
        return min(at, self._lead[0][0]) if self._lead else at

    def add(self, pcm: bytes, speech: bool, at: float) -> None:
        if not pcm:
            return
        self._last_at = at
        if self.wake_context and not speech:
            self._lead.append((at, pcm))
        if not self._frames:
            if not speech:
                return
            self._offset = self._lead[0][0] if self._lead else at
            self._frames.extend(data for _, data in self._lead)
        self._frames.append(pcm)
        if speech:
            self._lead.clear()
            self._speech_s += FRAME_S
            self._quiet = 0
        else:
            self._quiet += 1

    @property
    def speech_s(self) -> float:
        return self._speech_s

    @property
    def silence_s(self) -> float:
        return self._quiet * FRAME_S

    def ready(self) -> bool:
        """Кусок готов: набрали норму речи и попали в естественную паузу —
        или накопление тянется дольше предохранителя, паузы не дожидаясь."""
        if not self._frames or self._speech_s <= 0.0:
            return False
        if self._speech_s >= self.chunk_speech_s and self.silence_s >= PAUSE_FLUSH_S:
            return True
        return (self._last_at - self._offset) >= self.max_wall_s

    def take(self, *, carry: bool = False) -> tuple[float, bytes] | None:
        """На естественной паузе сохраняем для следующего куска только неотданный звук."""
        if not self._frames or self._speech_s <= 0.0:
            self.reset()
            return None
        tail = TAIL_FRAMES if self.wake_context else 0
        trim = max(0, self._quiet - tail)
        pcm = b"".join(self._frames[:len(self._frames) - trim])
        offset = self._offset
        if carry:
            while len(self._lead) > trim:
                self._lead.popleft()
        else:
            self._lead.clear()
        self._clear_chunk()
        return offset, pcm

    def reset(self) -> None:
        self._lead.clear()
        self._clear_chunk()

    def _clear_chunk(self) -> None:
        self._frames.clear()
        self._offset = 0.0
        self._speech_s = 0.0
        self._quiet = 0

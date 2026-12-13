"""Последние минуты микрофона — чтобы приложить к поручению его собственный звук.

`TrackRecorder` для этого не годится: он не копит тишину до речи, режет
хвост тишины и отдаёт звук в распознавание, после чего тот забыт. Поручение
же решается позже — после паузы и распознавания, — и запас тишины по краям
клипа нужен исполнителю, чтобы услышать фразу целиком.

Метка кадра — `Frame.at` (часы `time.monotonic` захвата), та же, что у
сессии: кадр с меткой `at` занимает [at, at + длительность) в тех же секундах, в
которых `TrackRecorder` и реплики считают смещения. Поэтому время поручения
переводится в кольцо простым сложением с нулём сессии.

Кольцо только в памяти: на диск попадает лишь клип принятого поручения.
"""
from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass

from vera_listener.hold import BYTES_PER_S

CAPACITY_S = 180.0
#: Кадр захвата — 512 отсчётов, 32 мс (vad.FRAME_SAMPLES).
FRAME_BYTES = 1024


@dataclass(frozen=True)
class Clip:
    pcm: bytes
    #: Сколько звука реально досталось до начала и после конца просьбы.
    lead_s: float
    tail_s: float


class MicRing:
    def __init__(self, capacity_s: float = CAPACITY_S):
        self._frames: deque[tuple[float, bytes]] = deque(
            maxlen=max(1, int(capacity_s * BYTES_PER_S / FRAME_BYTES)))
        self._lock = threading.Lock()

    def push(self, at: float, pcm: bytes) -> None:
        with self._lock:
            self._frames.append((at, pcm))

    def __len__(self) -> int:
        with self._lock:
            return len(self._frames)

    def cut(self, start: float, end: float, *, lead_s: float = 0.0,
            tail_s: float = 0.0) -> Clip | None:
        """[start − lead_s, end + tail_s], обрезанное тем, что ещё лежит в кольце.

        None — ни одного кадра в окне (кольцо пустое или уже ушло вперёд).
        """
        lo, hi = start - lead_s, end + tail_s
        with self._lock:
            picked = [(at, pcm) for at, pcm in self._frames
                      if at + len(pcm) / BYTES_PER_S > lo and at < hi]
        if not picked:
            return None
        first = picked[0][0]
        last = picked[-1][0] + len(picked[-1][1]) / BYTES_PER_S
        return Clip(pcm=b"".join(pcm for _, pcm in picked),
                    lead_s=min(lead_s, max(0.0, start - first)),
                    tail_s=min(tail_s, max(0.0, last - end)))

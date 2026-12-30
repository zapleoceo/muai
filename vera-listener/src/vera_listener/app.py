"""Сборка слушателя: захват → VAD → сессии → распознавание → очередь → отправка.

Три потока с разной ценой кадра. Главный поток делает только VAD и нарезку
(дёшево, нельзя тормозить), распознавание живёт отдельно (дорого, всплеском),
отправка — отдельно ещё раз, иначе минутный таймаут сети встал бы поперёк
захвата звука.

Здесь — только `Listener` и его поля. Методы разнесены по обязанностям:
`lifecycle.py` (запуск, остановка), `pump.py` (главный цикл), `recording.py`
(запись сессии), `command_flow.py` (поручения), `recognition.py` (поток
распознавания), `speaker_names.py` (имена говорящих), `sending.py` (поток
отправки), `menu_lines.py` (строки меню о failed/).
"""
from __future__ import annotations

import queue
import threading
import time
from datetime import datetime
from pathlib import Path

from vera_listener import ptt
from vera_listener.capture import MIC, SYSTEM, Capture, Frame
from vera_listener.command_audio import mic_ring_for
from vera_listener.command_flow import CommandFlow
from vera_listener.command_outbox import CommandOutbox, gateway_post, gateway_upload
from vera_listener.commands import CommandWatch
from vera_listener.config import Config
from vera_listener.diagnostics import CaptureActivity
from vera_listener.hold import BYTES_PER_S, Hold
from vera_listener.lifecycle import Lifecycle
from vera_listener.menu_lines import MenuLines
from vera_listener.outbox import Outbox
from vera_listener.preroll import PREROLL_S, PreRoll
from vera_listener.pump import CAPTURE_REPORT_S, FramePump
from vera_listener.recognition import Recognition
from vera_listener.recorder import LEAD_FRAMES, TrackRecorder
from vera_listener.recording import SessionRecording
from vera_listener.segmenter import Segmenter
from vera_listener.sender import Sender
from vera_listener.sending import Sending
from vera_listener.speaker_names import SpeakerNaming
from vera_listener.speakers import (
    OpenVinoSpeakerEmbedder,
    SpeakerSession,
    VoiceprintRegistry,
    keep_speech,
)
from vera_listener.status import Status
from vera_listener.transcriber import Transcriber
from vera_listener.vad import FRAME_S, SpeechDetector

#: Сколько системного звука держим, пока не ясно — созвон это или ролик.
#: Десять минут PCM16 16 кГц ≈ 19 МБ; дальше забываем самое старое.
HOLD_MAX_S = 600.0


class Listener(Lifecycle, FramePump, SessionRecording, CommandFlow, Recognition,
               SpeakerNaming, Sending, MenuLines):
    def __init__(self, config: Config, status: Status | None = None):
        self.config = config
        # Состояние для иконки в трее. Без трея это просто счётчики в памяти —
        # слушателю они не мешают и ничего не стоят.
        self.status = status or Status()
        self.frames: queue.Queue[Frame] = queue.Queue(maxsize=4000)
        self.jobs: queue.Queue[tuple] = queue.Queue()
        self.ptt = ptt.create(config, self.status, self.jobs)
        self.status.ptt_enabled = self.ptt is not None
        self.outbox = Outbox(config.queue_dir)
        self.capture = Capture(self.frames)
        self.transcriber = Transcriber(config)
        self.sender = Sender(config, self.outbox)
        self.commands = CommandOutbox(
            config.queue_dir, gateway_post(config.gateway_url, config.gateway_auth, config.root),
            upload=(gateway_upload(config.gateway_url, config.audio_token)
                    if config.audio_token else None),
            notice=self.status.note_problem)
        # Звук поручения режется отсюда, а не из `TrackRecorder`: тот теряет
        # тишину по краям и забывает звук сразу после распознавания.
        self.mic_ring = mic_ring_for(config)
        # Слежение за кодовой фразой — своё на каждую сессию, по её файлу:
        # задания распознавания несут путь, и по нему находят своё слежение
        # даже когда главный поток уже открыл следующую сессию.
        self._watches: dict[Path, CommandWatch] = {}
        # Хвост наблюдений system до сессии — см. preroll.py: без него
        # фраза, открывшая сессию, проверялась бы вслепую.
        wake_context = config.voice_commands and config.stt_backend == "tinyasr"
        self._preroll = PreRoll(PREROLL_S + (LEAD_FRAMES * FRAME_S if wake_context else 0))
        # Опознание говорящих. Хранилище отпечатков — одно на всё время
        # жизни слушателя, сессия опознания — своя на каждый разговор.
        self.voiceprints = VoiceprintRegistry(config.voiceprints_file)
        self._embedder = OpenVinoSpeakerEmbedder(config.speaker_model_dir)
        self._trim = keep_speech
        self._journal_dir = (config.voiceprint_journal_dir
                             if config.voiceprint_journal else None)
        self._speakers: SpeakerSession | None = None
        self.segmenter = Segmenter(silence_timeout_s=config.silence_timeout_s,
                                   max_session_s=config.max_session_s)
        self.detectors = {MIC: SpeechDetector(), SYSTEM: SpeechDetector()}
        self.recorders = {
            track: TrackRecorder(track, config.chunk_speech_s,
                                 max_wall_s=config.chunk_max_wall_s,
                                 wake_context=wake_context and track == MIC)
            for track in (MIC, SYSTEM)
        }
        self.session: Path | None = None
        self._session_wall: datetime | None = None
        self._session_zero: float = 0.0
        # Продолжение той же встречи после разреза по длительности: (id, номер
        # следующей части). None — следующая сессия начинает новую встречу.
        self._continues: tuple[str, int] | None = None
        self._meeting: tuple[str, int] | None = None
        # Системный звук сессии, ещё не прошедшей ворота: распознавать его
        # сразу — значит платить за каждый ютуб полностью (см. hold.py).
        self._held = Hold(int(HOLD_MAX_S * BYTES_PER_S))
        self._silent_ticks = 0
        self._capture_activity = CaptureActivity()
        self._capture_report_at = time.monotonic() + CAPTURE_REPORT_S
        self._session_activity: dict[Path, CaptureActivity] = {}
        self._stop = threading.Event()
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._worker: threading.Thread | None = None
        self._pump_thread: threading.Thread | None = None
        self._pumped = threading.Event()

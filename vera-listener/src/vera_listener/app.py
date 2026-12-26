"""Сборка слушателя: захват → VAD → сессии → распознавание → очередь → отправка.

Три потока с разной ценой кадра. Главный поток делает только VAD и нарезку
(дёшево, нельзя тормозить), распознавание живёт отдельно (дорого, всплеском),
отправка — отдельно ещё раз, иначе минутный таймаут сети встал бы поперёк
захвата звука.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from vera_listener.capture import MIC, SYSTEM, Capture, Frame
from vera_listener.command_audio import mic_ring_for, with_audio
from vera_listener.command_outbox import CommandOutbox, gateway_post, gateway_upload
from vera_listener.commands import CommandWatch
from vera_listener.config import Config
from vera_listener.counterpart import counterpart
from vera_listener.dedup import mark_echo
from vera_listener.diagnostics import CaptureActivity, command_stage
from vera_listener.gate import judge, system_audio_allowed
from vera_listener.hold import BYTES_PER_S, Hold
from vera_listener.outbox import BrokenQueueFile, Outbox, load_payload
from vera_listener.preroll import PreRoll
from vera_listener.recorder import PAUSE_FLUSH_S, TrackRecorder
from vera_listener.segmenter import Closed, Segmenter
from vera_listener.sender import ACCESS_CODES, Sender
from vera_listener.speakers import (
    OpenVinoSpeakerEmbedder,
    SpeakerSession,
    VoiceprintRegistry,
    keep_speech,
)
from vera_listener.status import DEAF, IDLE, TALKING, Status
from vera_listener.transcriber import Transcriber, pcm_to_float, slice_seconds
from vera_listener.vad import FRAME_S, SpeechDetector
from vera_listener.winctx import active_audio_app, foreground_window_title

log = logging.getLogger("listener")

CONTEXT_POLL_S = 2.0
#: Сколько системного звука держим, пока не ясно — созвон это или ролик.
#: Десять минут PCM16 16 кГц ≈ 19 МБ; дальше забываем самое старое.
HOLD_MAX_S = 600.0
#: сколько секунд без кадров считаем глухотой, а не переоткрытием устройства
DEAF_AFTER_TICKS = 3
CAPTURE_REPORT_S = 60.0
#: Сколько `stop()` ждёт очередь распознавания. Выход из трея не должен
#: висеть минутами, а за несколько секунд успевает закрыться сессия и решиться
#: поручение. Не успело — поручение сохраняется неподтверждённым
#: (`CommandWatch.suspend`), сессию при следующем запуске подберёт `recover`.
STOP_DRAIN_S = 5.0
#: Сколько поток остановки ждёт, пока главный цикл отпустит нарезку.
PUMP_EXIT_S = 2.0
#: Имена строк в меню слушателя (`Status.note_problem`).
SESSIONS_REJECTED = "sessions_rejected"
FAILED_UNKNOWN = "sessions_failed_unknown"
#: Метка конца очереди распознавания: её кладёт `stop()` после хвоста записи.
STOP_JOB: tuple = ("stop",)


class Listener:
    def __init__(self, config: Config, status: Status | None = None):
        self.config = config
        # Состояние для иконки в трее. Без трея это просто счётчики в памяти —
        # слушателю они не мешают и ничего не стоят.
        self.status = status or Status()
        self.frames: queue.Queue[Frame] = queue.Queue(maxsize=4000)
        self.jobs: queue.Queue[tuple] = queue.Queue()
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
        self._preroll = PreRoll()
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
                                 max_wall_s=config.chunk_max_wall_s)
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

    def run(self) -> None:
        from vera_listener.device import report

        # Ни подбор, ни возврат из failed не имеют права сорвать запуск:
        # ошибку файла они ловят сами, а это — последний рубеж.
        for step in (self.outbox.recover, self.requeue_failed):
            try:
                step()
            except Exception as e:                      # noqa: BLE001
                log.exception("разбор очереди при запуске споткнулся: %s", e)
        self.capture.start()
        threading.Thread(target=report, args=(self.config.root, self._stop, self.config),
                         kwargs={"status": self.status},
                         name="device-status", daemon=True).start()
        self.start_worker()
        threading.Thread(target=self._send, name="sender", daemon=True).start()
        threading.Thread(target=self.commands.run, args=(self._stop,),
                         name="commands", daemon=True).start()
        log.info("слушаю: микрофон + системный звук, очередь %s", self.config.queue_dir)
        self._pump_thread = threading.current_thread()
        try:
            self._pump()
        except KeyboardInterrupt:
            log.info("остановка по Ctrl+C")
        finally:
            self._pumped.set()
            self.stop()

    def start_worker(self) -> None:
        """Поток распознавания. Отдельно от `run`, чтобы `stop` знал, чего ждать."""
        self._worker = threading.Thread(target=self._work, name="stt", daemon=True)
        self._worker.start()

    def requeue_failed(self) -> tuple[int, int]:
        """Разговоры, отложенные в failed/ из-за отказа доступа, — снова в очередь.

        Один раз при запуске: новое правило (`sender.is_poison`) с такими кодами
        в failed/ больше не кладёт. Без сохранённой причины файл остаётся, а
        их число видно в меню. → (вернули, без причины).
        """
        back, unknown = self.outbox.requeue_failed(ACCESS_CODES)
        self.status.note_problem(
            FAILED_UNKNOWN,
            f"разговоров в failed без сохранённой причины: {unknown}, оставлены "
            "на месте" if unknown else None)
        return back, unknown

    def stop(self) -> None:
        """Остановка без потерь: дождаться распознавания, но не дольше
        `STOP_DRAIN_S`; поручение без решения сохранить на диск.

        Зовут дважды — из трея («Выход») и из `run` по выходу цикла. Работает
        только первый вызов. Поток трея сначала ждёт, пока главный цикл
        отпустит нарезку: трогать её из двух потоков разом нельзя.
        """
        self._stop.set()
        pump = self._pump_thread
        if pump is not None and pump is not threading.current_thread():
            self._pumped.wait(PUMP_EXIT_S)
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            try:
                closed = self.segmenter.flush(time.monotonic())
                if closed:
                    self._finish(closed)
            finally:
                # Метка — после хвоста записи: поток распознавания разбирает
                # очередь до неё и только потом выходит. По одному `_stop` он
                # видел «стоп и пусто» раньше, чем хвост попадал в очередь, и
                # последняя фраза терялась.
                self.jobs.put(STOP_JOB)
            self.capture.stop()
            self._drain(STOP_DRAIN_S)

    def _drain(self, limit_s: float) -> None:
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=limit_s)
            if worker.is_alive():
                log.warning("остановка: распознавание не уложилось в %.0fс, "
                            "заданий осталось %d — их звук теряется", limit_s,
                            self.jobs.qsize())
        # Уложилось — слежений уже нет, закрытие сессии их сняло. Нет —
        # поручение сохраняется, а не ждёт процесса, которого сейчас не станет.
        saved = 0
        for watch in list(self._watches.values()):
            try:
                saved += watch.suspend()
            except Exception as e:                      # noqa: BLE001
                # Одно слежение не должно утащить остальные и сорвать выход.
                log.error("остановка: поручения сессии %s не сохранились (%s)",
                          watch.session_id, type(e).__name__)
        if saved:
            log.info("остановка: %d поручений ждут на диске следующего запуска", saved)

    def _pump(self) -> None:
        app: str | None = None
        title: str | None = None
        polled = 0.0
        while not self._stop.is_set():
            try:
                frame = self.frames.get(timeout=1.0)
            except queue.Empty:
                self._tick_idle()
                continue
            if self.status.pause.active():
                self._hold_paused()
                continue
            if frame.track == MIC and self.mic_ring is not None:
                self.mic_ring.push(frame.at, frame.pcm)
            if self._silent_ticks:
                self._silent_ticks = 0
                if self.segmenter.current is None:
                    self.status.set_state(IDLE)

            speech = self.detectors[frame.track].is_speech(frame.pcm)
            now = time.monotonic()
            self._capture_activity.observe(frame.track, now, speech, frame.pcm)
            self._report_capture(now)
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
            if frame.track == SYSTEM:
                self._preroll.observe(frame.at, FRAME_S, speech)

    def _hold_paused(self) -> None:
        """Пауза владельца: кадр отброшен до детектора речи, а открытый разговор
        закрыт тем, что успело записаться до паузы."""
        if self.segmenter.current is None:
            return
        closed = self.segmenter.flush(time.monotonic())
        if closed:
            self._finish(closed)

    def _tick_idle(self) -> None:
        """Кадров нет (устройство переоткрывается) — но тишина всё равно течёт."""
        self._silent_ticks += 1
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

    def _ensure_open(self) -> None:
        session = self.segmenter.current
        if self.session is not None or session is None:
            return
        self._session_zero = session.started_at
        self._session_wall = self._wall(session.started_at)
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

    def _deliver(self, command: dict[str, Any], session_zero: float) -> None:
        """`start`/`end` поручения — часы сессии, кольцо — часы захвата."""
        if self.mic_ring is None:
            self.commands.put(command)
            return
        self.commands.put(*with_audio(command, self.mic_ring, session_zero))

    def _replay_preroll(self, watch: CommandWatch) -> None:
        replayed = self._preroll.replay(
            lambda at, duration, speech: watch.hear(SYSTEM, at, duration, speech),
            self._session_zero)
        log.info("pre-roll системной дорожки: %d кадров", replayed)

    def _record(self, frame: Frame, speech: bool) -> None:
        session = self.session
        activity = self._session_activity.get(session) if session is not None else None
        if activity is not None:
            activity.observe(frame.track, frame.at, speech)
        recorder = self.recorders[frame.track]
        recorder.add(frame.pcm, speech, frame.at - self._session_zero)
        watch = self._watches.get(self.session) if self.session else None
        if watch is not None:
            watch.hear(frame.track, frame.at - self._session_zero, FRAME_S, speech)
        if recorder.ready():
            self._queue_chunk(frame.track, via_ready=True)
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
            self._queue_chunk(MIC)
        if self._held and self._system_confirmed():
            self._flush_held()

    def _queue_chunk(self, track: str, *, via_ready: bool = False) -> None:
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
        taken = recorder.take()
        if not taken or self.session is None:
            return
        if forced:
            log.info("дорожка %s: кусок закрыт по предохранителю (%.0fс без "
                    "паузы ≥2с), не дожидаясь естественной остановки",
                    track, self.config.chunk_max_wall_s)
        offset, pcm = taken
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

    def _name_speakers(self, utterances: list[dict[str, Any]], closed: Closed,
                       speakers: SpeakerSession | None) -> int:
        """Проставить имена говорящих в репликах. → сколько реплик названо.

        Имена меняются НА МЕСТЕ, потому что разметка говорящих — свойство
        реплики, а не отдельный список: иначе их пришлось бы сводить по
        смещению ещё раз, уже на сервере.
        """
        if speakers is None:
            return 0
        who = counterpart(closed.session.app, closed.session.window_title)
        try:
            names = speakers.resolve(who, app=closed.session.app)
        except Exception as e:                          # noqa: BLE001
            # Разметка говорящих — надстройка над разговором. Текст уже
            # распознан и ценнее её: сбой не имеет права утащить сессию.
            log.warning("имена говорящих не проставились (%s)", type(e).__name__)
            return 0
        # Реплика без отпечатка (слишком короткий срез, сбой модели) осталась
        # бы безымянной среди названных — и один человек выглядел бы как двое:
        # часть его реплик «Вадим», часть «собеседник». Когда голос в разговоре
        # ОДИН, догадываться не о чем: других кандидатов нет. Когда их
        # несколько — оставляем без имени, приписать наугад хуже. Нашло ревью.
        distinct = set(names.values())
        if distinct:
            fallback = next(iter(distinct)) if len(distinct) == 1 else None
        elif who is not None and who.is_direct:
            # Отпечатков не набралось ВООБЩЕ — все реплики короче порога, шум,
            # сбой модели. Но приложение подтвердило личку, и кто на том конце,
            # известно без всякого звука. Промолчать здесь значило бы потерять
            # имя ровно там, где сомнений в нём нет.
            fallback = who.name
            log.info("отпечатков не набралось ни одного — имя берём из "
                     "заголовка подтверждённой лички (%s)", who.name)
        else:
            fallback = None

        # Отброшенный отпечаток и отсутствие отпечатка — разные вещи. У первой
        # реплики вектор БЫЛ и как раз ни с кем не сошёлся; подставить ей
        # единственное оставшееся имя значило бы приписать человеку чужие
        # слова. Исключение — подтверждённая приложением личка: там собеседник
        # известен помимо всякого звука. Нашло ревью.
        blocked: set[float] = (set() if who is not None and who.is_direct
                               else speakers.unconfirmed)

        named = missing = 0
        for utterance in utterances:
            if utterance.get("stream") != SYSTEM:
                continue
            key = round(float(utterance.get("at", 0.0)), 2)
            name = names.get(key) or (None if key in blocked else fallback)
            if name:
                utterance["speaker"] = name
                named += 1
            else:
                missing += 1
        if missing:
            log.info("реплик без опознанного голоса: %d из %d",
                     missing, named + missing)
        return named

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

    def _tick_watches(self) -> None:
        """Поручения, ждущие решения по эху, пересматриваются и без новых кусков."""
        for watch in list(self._watches.values()):
            watch.tick()

    def _close_watch(self, path: Path) -> CommandWatch | None:
        watch = self._watches.pop(path, None)
        if watch is not None:
            watch.close()
        return watch

    def _log_diagnostics(self, path: Path, watch: CommandWatch | None,
                         gate_reason: str) -> None:
        activity = self._session_activity.pop(path, CaptureActivity())
        mic = activity.tracks[MIC]
        system = activity.tracks[SYSTEM]
        hits = watch.codeword_hits if watch is not None else 0
        queued = watch.commands_queued if watch is not None else 0
        stage = (command_stage(activity, hits, queued)
                 if self.config.voice_commands else "commands_disabled")
        log.info("command_pipeline session=%s gate=%s stage=%s "
                 "mic_frames=%d mic_vad=%d mic_asr_attempts=%d mic_text_segments=%d "
                 "system_frames=%d system_vad=%d system_asr_attempts=%d "
                 "codeword_hits=%d commands_queued=%d",
                 path.name, gate_reason, stage, mic.frames, mic.vad_frames,
                 mic.asr_attempts, mic.asr_segments, system.frames,
                 system.vad_frames, system.asr_attempts, hits, queued)

    def _run_job(self, job: tuple) -> None:
        kind = job[0]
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

    def _send(self) -> None:
        while not self._stop.is_set():
            try:
                # Подбор брошенных сессий — здесь, а не только при старте:
                # перезапуск посреди разговора оставлял файл моложе минуты, и
                # он лежал в open/ до следующего перезапуска (17.09, потеряна
                # была бы отправка 1281 реплики). Свои незакрытые файлы очередь
                # защищает сама — передавать ей сюда нечего.
                self.outbox.recover()
                sent, left = self.sender.flush()
                self.status.note_sent(sent, left)
                self._note_rejected_sessions()
            except Exception as e:
                log.exception("отправщик споткнулся: %s", e)
                self.status.note_error(f"{type(e).__name__}: {e}")
            self._stop.wait(max(self.config.send_interval_s, self.sender.backoff_s))

    def _note_rejected_sessions(self) -> None:
        """Строка в меню: число и код, без тела ответа и без реплик."""
        if self.sender.rejected:
            self.status.note_problem(
                SESSIONS_REJECTED,
                f"сервер не принял разговоров: {self.sender.rejected} "
                f"({self.sender.rejected_kind}), они в failed")

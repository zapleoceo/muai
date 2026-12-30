"""Opt-in push-to-talk for the verified Acer F23 hold. No keyboard hook."""

from __future__ import annotations

import logging
import sys
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from vera_listener.capture import MIC, SYSTEM, Frame
from vera_listener.command_audio import declare, encode_wav
from vera_listener.command_guard import LAG_S, OWN, VAD_SLACK_S, SystemTrack
from vera_listener.command_intake import Pending, payload
from vera_listener.hold import BYTES_PER_S
from vera_listener.mic_ring import Clip
from vera_listener.pause import Pause
from vera_listener.vad import FRAME_S

log = logging.getLogger("listener.ptt")
MAX_SECONDS = 200
MAX_TEXT = 12_000
MIC_GAP_S = 0.25
MIN_SECONDS = 0.25


@dataclass
class Recording:
    start: float
    wall: datetime
    focus: int
    system: SystemTrack
    pcm: bytearray
    pause: Pause
    checkpoint: int
    last_mic: float
    voiced: int = 0


class PushToTalk:
    def __init__(self, desktop, status, jobs):
        self.desktop, self.status, self.jobs = desktop, status, jobs
        self.recent = deque(maxlen=int((VAD_SLACK_S + 1) / FRAME_S))
        self.current: Recording | None = None
        self.waiting: deque[Recording] = deque()
        self.armed = False
        self.last = 0.0

    def cancel(self) -> None:
        self.current = None
        self.armed = False
        self.status.ptt.clear()
        self.recent.clear()
        self.waiting.clear()

    def _release_ready(self, now: float) -> None:
        # SYSTEM and MIC run on separate capture threads. Their timestamps
        # mark the same end of each 32 ms frame. Guard's 1 s jitter allowance
        # must never turn an as-yet-unseen tail into evidence of silence.
        while self.waiting:
            rec = self.waiting[0]
            if now - rec.last_mic > LAG_S:
                log.warning("PTT: missing loopback tail")
            elif not self.recent or self.recent[-1][0] < rec.last_mic:
                break
            elif rec.pause.checkpoint() == rec.checkpoint:
                self.jobs.put(("ptt", rec))
            self.waiting.popleft()

    def consume(self, frame: Frame, speech: bool, now: float) -> bool:
        if frame.track == SYSTEM:
            if self.current and now - self.last > MIC_GAP_S:
                self.cancel()
            self.recent.append((frame.at, speech))
            if self.current:
                self.current.system.hear(frame.at, FRAME_S, speech)
            for rec in self.waiting:
                rec.system.hear(frame.at, FRAME_S, speech)
            self._release_ready(now)
            return False
        if frame.track != MIC:
            return False
        self._release_ready(now)
        try:
            return self._mic(frame, speech, now)
        except OSError:
            self.cancel()
            log.warning("PTT: desktop unavailable")
            return True

    def _mic(self, frame: Frame, speech: bool, now: float) -> bool:
        down = self.desktop.ptt_down()
        stale = now - frame.at > 0.2 or frame.at - self.last > MIC_GAP_S
        self.last = frame.at
        rec = self.current
        if not down and rec is None:
            self.armed = not stale
            return False
        if not self.armed:
            return True
        focus = self.desktop.ptt_focus()
        checkpoint = self.status.pause.checkpoint()
        if (stale or not focus or not self.desktop.available() or self.desktop.ptt_cancel()
                or checkpoint is None or (rec and (rec.focus != focus or rec.checkpoint != checkpoint))):
            self.cancel()
            return True
        if rec is None:
            rec = self.current = Recording(frame.at, datetime.now(UTC), focus, SystemTrack(),
                                           bytearray(), self.status.pause, checkpoint, frame.at)
            for at, active in self.recent:
                rec.system.hear(at, FRAME_S, active)
        if down:
            rec.last_mic = frame.at
            rec.pcm.extend(frame.pcm)
            rec.voiced += int(speech)
            if frame.at - rec.start >= 0.08:
                self.status.ptt.set()
            if len(rec.pcm) < MAX_SECONDS * BYTES_PER_S:
                return True
            # Stay disarmed until we observe F23 up, even during a long hold.
            self.armed = False
        self.current = None
        self.status.ptt.clear()
        # The Copilot key also emits a short tap before the sustained F23.
        if rec.voiced >= 3 and len(rec.pcm) >= MIN_SECONDS * BYTES_PER_S:
            self.waiting.append(rec)
            self._release_ready(now)
        return True


def create(config, status, jobs) -> PushToTalk | None:
    if (sys.platform != "win32" or not config.voice_commands or not config.audio_token
            or not (config.root / "acer-ptt.enabled").is_file()):
        return None
    from vera_listener.ptt_windows import ButtonDesktop

    try:
        desktop = ButtonDesktop()
    except (OSError, AttributeError):
        log.warning("PTT: Windows input unavailable")
        return None
    log.info("PTT: Acer F23 enabled")
    return PushToTalk(desktop, status, jobs)


def deliver(rec: Recording, transcriber, outbox) -> None:
    if rec.pause.checkpoint() != rec.checkpoint:
        return
    pcm = bytes(rec.pcm)
    duration = len(pcm) / BYTES_PER_S
    text = " ".join(s.text.strip() for s in transcriber.transcribe(pcm, track=MIC) if s.text.strip())
    if not text or len(text) > MAX_TEXT or not any(c.isalnum() for c in text):
        log.info("PTT: no usable speech")
        return
    verdict = rec.system.verdict(rec.start, rec.last_mic + FRAME_S, text, final=True)
    if verdict != OWN:
        log.warning("PTT: command withheld (%s)", verdict)
        return
    key = "ptt-" + uuid4().hex
    pending = Pending(at=0.0, fragment=[(0.0, duration, text)], instruction=text, closed=True)
    command = payload(pending, command_id=key, session_id=key, started=rec.wall, app=None,
                      window_title=None, speakers_silent=True, guard=verdict)
    if command["kind"] != "command":
        if len(pcm) < MAX_SECONDS * BYTES_PER_S:
            log.info("PTT: unfinished utterance")
            return
        # The cap can cut through a sentence. Preserve the message and
        # signal uncertainty instead of dropping a full 200 s recording.
        command.update(kind="command", instruction=text, doubts=["unclosed"])
    wav = encode_wav(pcm)
    command["audio"] = declare(wav, Clip(pcm, 0, 0))
    rec.pause.commit_if_live(rec.checkpoint, lambda: outbox.put(command, wav))

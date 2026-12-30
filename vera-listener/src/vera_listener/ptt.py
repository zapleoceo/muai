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
from vera_listener.command_guard import OWN, VAD_SLACK_S, SystemTrack
from vera_listener.command_intake import Pending, payload
from vera_listener.hold import BYTES_PER_S
from vera_listener.mic_ring import Clip
from vera_listener.vad import FRAME_S

log = logging.getLogger("listener.ptt")
MAX_SECONDS = 30
MIN_SECONDS = 0.25


@dataclass
class Recording:
    start: float
    wall: datetime
    focus: int
    system: SystemTrack
    pcm: bytearray
    voiced: int = 0


class PushToTalk:
    def __init__(self, desktop, status, jobs):
        self.desktop, self.status, self.jobs = desktop, status, jobs
        self.recent = deque(maxlen=int((VAD_SLACK_S + 1) / FRAME_S))
        self.current: Recording | None = None
        self.armed = False
        self.last = 0.0

    def cancel(self) -> None:
        self.current = None
        self.armed = False
        self.status.ptt.clear()
        self.recent.clear()

    def consume(self, frame: Frame, speech: bool, now: float) -> bool:
        if frame.track == SYSTEM:
            self.recent.append((frame.at, speech))
            if self.current:
                self.current.system.hear(frame.at, FRAME_S, speech)
            return False
        if frame.track != MIC:
            return False
        try:
            return self._mic(frame, speech, now)
        except OSError:
            self.cancel()
            log.warning("PTT: desktop unavailable")
            return True

    def _mic(self, frame: Frame, speech: bool, now: float) -> bool:
        down = self.desktop.ptt_down()
        stale = now - frame.at > 0.2 or frame.at - self.last > 0.25
        self.last = frame.at
        rec = self.current
        if not down and rec is None:
            self.armed = not stale
            return False
        if not self.armed:
            return True
        focus = self.desktop.ptt_focus()
        if (stale or not focus or not self.desktop.available() or self.desktop.ptt_cancel()
                or (rec and (rec.focus != focus or frame.at - rec.start > MAX_SECONDS))):
            self.cancel()
            return True
        if rec is None:
            rec = self.current = Recording(frame.at, datetime.now(UTC), focus, SystemTrack(), bytearray())
            for at, active in self.recent:
                rec.system.hear(at, FRAME_S, active)
        if down:
            rec.pcm.extend(frame.pcm)
            rec.voiced += int(speech)
            if frame.at - rec.start >= 0.08:
                self.status.ptt.set()
        else:
            self.current = None
            self.status.ptt.clear()
            # The Copilot key also emits a short tap before the sustained F23.
            if rec.voiced >= 3 and len(rec.pcm) >= MIN_SECONDS * BYTES_PER_S:
                self.jobs.put(("ptt", rec))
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
    pcm = bytes(rec.pcm)
    duration = len(pcm) / BYTES_PER_S
    text = " ".join(s.text.strip() for s in transcriber.transcribe(pcm, track=MIC) if s.text.strip())
    if not text or len(text) > 2000 or not any(c.isalnum() for c in text):
        log.info("PTT: no usable speech")
        return
    rec.system.hear(rec.start, duration, True, system=False)
    verdict = rec.system.verdict(rec.start, rec.start + duration, text, final=True)
    if verdict != OWN:
        log.warning("PTT: command withheld (%s)", verdict)
        return
    key = "ptt-" + uuid4().hex
    pending = Pending(at=0.0, fragment=[(0.0, duration, text)], instruction=text, closed=True)
    command = payload(pending, command_id=key, session_id=key, started=rec.wall, app=None,
                      window_title=None, speakers_silent=True, guard=verdict)
    if command["kind"] != "command":
        log.info("PTT: unfinished utterance")
        return
    wav = encode_wav(pcm)
    command["audio"] = declare(wav, Clip(pcm, 0, 0))
    outbox.put(command, wav)

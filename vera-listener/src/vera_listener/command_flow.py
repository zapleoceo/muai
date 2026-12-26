"""Поручения в слушателе: доставка в очередь, слежения сессий, их итог в логе.

Часть `Listener` (см. app.py). Само слежение за фразой — `commands.py`, очередь
поручений — `command_outbox.py`; здесь их стыки с сессиями слушателя.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from vera_listener.capture import MIC, SYSTEM
from vera_listener.command_audio import with_audio
from vera_listener.commands import CommandWatch
from vera_listener.diagnostics import CaptureActivity, command_stage

log = logging.getLogger("listener")


class CommandFlow:
    """Слежения за кодовой фразой: по одному на сессию, по её файлу."""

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

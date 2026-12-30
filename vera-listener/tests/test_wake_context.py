"""Проверяем настоящую очередь PCM до TinyASR, без устройства и модели."""
from __future__ import annotations

from math import ceil
from pathlib import Path
from types import SimpleNamespace

import pytest

from vera_listener import pump
from vera_listener.app import Listener
from vera_listener.capture import MIC, SYSTEM, Frame
from vera_listener.command_guard import BLIND, ECHO
from vera_listener.config import Config
from vera_listener.recorder import (
    LEAD_FRAMES,
    PAUSE_FLUSH_S,
    TAIL_FRAMES,
    TrackRecorder,
)
from vera_listener.stitch import Segment
from vera_listener.vad import FRAME_BYTES, FRAME_S

START = 100.0
QUIET = bytes(FRAME_BYTES)
SOFT = b"a" * FRAME_BYTES
LOUD = b"b" * FRAME_BYTES
BUTTON = b"c" * FRAME_BYTES
PAUSE = ceil(PAUSE_FLUSH_S / FRAME_S)


@pytest.fixture(autouse=True)
def no_desktop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pump, "active_audio_app", lambda: "zoom.exe")
    monkeypatch.setattr(pump, "foreground_window_title", lambda: None)


def listener(root: Path, *, backend: str = "tinyasr", commands: bool = True) -> Listener:
    app = Listener(Config(root=root, internal_secret="x", stt_backend=backend,
                          voice_commands=commands, codeword="Вера, проснись"))
    for detector in app.detectors.values():
        detector.is_speech = lambda pcm: pcm in (LOUD, BUTTON)
    return app


def play(app: Listener, frames: list[bytes], start: float = START, track: str = MIC) -> float:
    app._stop.clear()
    for i, pcm in enumerate(frames):
        app.frames.put(Frame(track, start + i * FRAME_S, pcm))
    original = app.frames.get

    def get(timeout: float) -> Frame:
        frame = original(timeout=timeout)
        if app.frames.empty():
            app._stop.set()
        return frame

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app.frames, "get", get)
        app._pump()
    return start + len(frames) * FRAME_S


def chunks(app: Listener) -> list[tuple]:
    return [job for job in app.jobs.queue if job[0] == "chunk" and job[2] == MIC]


def test_no_job_from_empty_or_unconfirmed_audio() -> None:
    mic = TrackRecorder(MIC, 1, wake_context=True)
    mic.add(SOFT, False, START)
    mic.add(b"", True, START + FRAME_S)
    assert mic.speech_s == 0 and not mic.ready()
    assert mic.take() is None


def test_forced_cut_during_short_pause_does_not_repeat_tail() -> None:
    mic = TrackRecorder(MIC, 1, max_wall_s=10 * FRAME_S, wake_context=True)
    mic.add(LOUD, True, 0.0)
    for i in range(1, 11):
        mic.add(SOFT, False, i * FRAME_S)
    assert mic.ready()
    assert mic.take(carry=True) == (0, LOUD + SOFT * 8)
    mic.add(LOUD, True, 11 * FRAME_S)
    assert mic.take() == (9 * FRAME_S, SOFT * 2 + LOUD)


def test_first_wake_includes_bounded_context_without_counting_it_as_speech(tmp_path: Path) -> None:
    app = listener(tmp_path)
    at = play(app, [QUIET] * 200 + [SOFT] * LEAD_FRAMES)
    assert app.session is None and app.jobs.empty()
    play(app, [LOUD] + [QUIET] * PAUSE, at)
    [job] = chunks(app)
    assert app._session_zero == pytest.approx(at - LEAD_FRAMES * FRAME_S)
    assert job[3] == 0.0
    assert job[4] == SOFT * 47 + LOUD + QUIET * 8
    assert app.segmenter.current.speech_s == {MIC: FRAME_S}
    app.transcriber.transcribe = lambda pcm, track: (
        [Segment(0, 1.4, "Вера, проснись"), Segment(1.4, 1.6, "проверь тест")]
        if pcm.startswith(SOFT) else [])
    app._run_job(job)
    assert app._watches[app.session].codeword_hits == 1


@pytest.mark.parametrize("extra", [0, 4, 100])
def test_wake_straddling_flush_preserves_capture_offset(tmp_path: Path, extra: int) -> None:
    app = listener(tmp_path)
    gap = [QUIET] * (PAUSE - LEAD_FRAMES + extra) + [SOFT] * LEAD_FRAMES
    play(app, [LOUD, *gap, LOUD, *([QUIET] * PAUSE)])
    first, second = chunks(app)
    assert first[4] == LOUD + QUIET * TAIL_FRAMES
    assert second[3] == pytest.approx((1 + len(gap) - LEAD_FRAMES) * FRAME_S)
    assert second[4] == SOFT * LEAD_FRAMES + LOUD + QUIET * TAIL_FRAMES
    assert first[3] + len(first[4]) / FRAME_BYTES * FRAME_S <= second[3]


@pytest.mark.parametrize("boundary", ["pause", "ptt", "gap", "idle"])
@pytest.mark.parametrize("active", [False, True])
def test_no_prefix_crosses_a_boundary(tmp_path: Path, boundary: str, active: bool) -> None:
    app = listener(tmp_path)
    at = play(app, ([LOUD] if active else []) + [SOFT] * 10)
    if boundary == "pause":
        app.status.pause.set(None)
        at = play(app, [BUTTON], at)
        app.status.pause.clear()
    elif boundary == "ptt":
        app.ptt = SimpleNamespace(consume=lambda frame, speech, now: frame.pcm == BUTTON)
        at = play(app, [BUTTON] * 3, at)
    elif boundary == "gap":
        at += 0.4
    else:
        app._tick_idle()
    play(app, [LOUD] + [QUIET] * PAUSE, at)
    jobs = chunks(app)
    assert len(jobs) == 1 + int(active)
    assert jobs[-1][4] == LOUD + QUIET * TAIL_FRAMES
    assert app._session_zero + jobs[-1][3] == pytest.approx(at)
    assert all(BUTTON not in job[4] for job in jobs)


@pytest.mark.parametrize(("backend", "commands"), [("whisper", True), ("tinyasr", False)])
def test_other_modes_still_trim_both_edges(tmp_path: Path, backend: str, commands: bool) -> None:
    app = listener(tmp_path, backend=backend, commands=commands)
    play(app, [SOFT, LOUD, QUIET])
    app._queue_chunk(MIC)
    [job] = chunks(app)
    assert job[4] == LOUD
    assert app._session_zero == pytest.approx(START + FRAME_S)


@pytest.mark.parametrize(("coverage", "expected"), [(True, ECHO), (False, BLIND)])
def test_system_first_and_guard_keep_the_same_timebase(
        tmp_path: Path, coverage: bool, expected: str) -> None:
    app = listener(tmp_path)
    play(app, [QUIET] * (300 + LEAD_FRAMES), START - 300 * FRAME_S, SYSTEM)
    at = play(app, [SOFT] * LEAD_FRAMES)
    play(app, [LOUD], at, SYSTEM)
    play(app, [LOUD] + [QUIET] * PAUSE, at)
    if coverage:
        play(app, [QUIET] * PAUSE, at + FRAME_S, SYSTEM)
    app._queue_chunk(SYSTEM)
    mic, system = list(app.jobs.queue)
    assert mic[3:5] == (0, SOFT * LEAD_FRAMES + LOUD + QUIET * TAIL_FRAMES)
    assert system[3] == pytest.approx(at - START)
    assert system[4] == LOUD
    watch = app._watches[app.session]
    assert watch.system.verdict(0, 1.6, "Вера, проснись", final=True) == expected

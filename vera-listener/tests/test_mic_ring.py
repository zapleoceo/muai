"""Кольцо микрофона: помнит последние минуты и режет окно по часам захвата."""
from __future__ import annotations

import threading

import pytest

from vera_listener.mic_ring import FRAME_BYTES, MicRing

FRAME_S = 0.032


def _filled(seconds: float, *, start: float = 100.0,
            capacity_s: float = 180.0) -> MicRing:
    ring = MicRing(capacity_s)
    for i in range(int(seconds / FRAME_S)):
        ring.push(start + i * FRAME_S, bytes([i % 256]) * FRAME_BYTES)
    return ring


def test_capacity_is_about_three_minutes():
    ring = _filled(200.0)
    assert len(ring) == int(180.0 / FRAME_S)


def test_wraparound_forgets_the_oldest():
    ring = _filled(20.0, capacity_s=10.0)
    assert ring.cut(100.0, 105.0) is None
    clip = ring.cut(115.0, 116.0)
    assert clip is not None and len(clip.pcm) > 0


def test_cut_takes_the_requested_window_with_margins():
    ring = _filled(30.0)
    clip = ring.cut(110.0, 115.0, lead_s=1.5, tail_s=1.5)
    assert clip is not None
    assert clip.lead_s == pytest.approx(1.5)
    assert clip.tail_s == pytest.approx(1.5)
    assert len(clip.pcm) / 32_000 == pytest.approx(8.0, abs=2 * FRAME_S)


def test_lead_is_clipped_by_what_the_ring_still_holds():
    ring = _filled(30.0)
    clip = ring.cut(100.5, 105.0, lead_s=1.5, tail_s=1.5)
    assert clip is not None
    assert clip.lead_s == pytest.approx(0.5)
    assert clip.tail_s == pytest.approx(1.5)


def test_tail_is_clipped_when_capture_has_not_reached_it():
    ring = _filled(10.0)
    last_end = 100.0 + int(10.0 / FRAME_S) * FRAME_S
    clip = ring.cut(105.0, last_end - 0.5, lead_s=1.5, tail_s=1.5)
    assert clip is not None
    assert clip.tail_s == pytest.approx(0.5, abs=1e-6)


def test_empty_ring_or_window_in_the_future_gives_nothing():
    assert MicRing().cut(0.0, 1.0, lead_s=1.5, tail_s=1.5) is None
    assert _filled(5.0).cut(500.0, 501.0) is None


def test_frames_come_out_in_capture_order():
    ring = MicRing()
    for i in range(3):
        ring.push(float(i) * FRAME_S, bytes([i]) * FRAME_BYTES)
    clip = ring.cut(0.0, 1.0)
    assert clip is not None
    assert clip.pcm == b"".join(bytes([i]) * FRAME_BYTES for i in range(3))


def test_push_and_cut_from_different_threads():
    ring = MicRing(capacity_s=5.0)

    def feed() -> None:
        for i in range(5000):
            ring.push(i * FRAME_S, b"\0" * FRAME_BYTES)

    writer = threading.Thread(target=feed)
    writer.start()
    while writer.is_alive():
        ring.cut(0.0, 1e9)
    writer.join()
    assert len(ring) == int(5.0 / FRAME_S)

"""Пауза из трея: срок, «до снятия», переживает перезапуск, не включает запись тайком."""
from __future__ import annotations

from vera_listener.pause import CHOICES, Pause
from vera_listener.status import IDLE, PAUSED, Status
from vera_listener.tray import tooltip


class Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_pause_for_a_period_ends_by_itself(tmp_path):
    clock = Clock()
    pause = Pause(tmp_path / "pause.json", clock)
    pause.set(30 * 60)
    assert pause.active()
    clock.now += 30 * 60 - 1
    assert pause.active()
    clock.now += 2
    assert not pause.active()
    assert not (tmp_path / "pause.json").exists()


def test_until_resumed_lasts_until_cleared(tmp_path):
    clock = Clock()
    pause = Pause(tmp_path / "pause.json", clock)
    pause.set(None)
    clock.now += 10 * 24 * 3600
    assert pause.active()
    assert pause.label() == "на паузе до снятия"
    pause.clear()
    assert not pause.active()


def test_pause_survives_restart(tmp_path):
    clock = Clock()
    Pause(tmp_path / "pause.json", clock).set(3600)
    restarted = Pause(tmp_path / "pause.json", clock)
    assert restarted.active()
    Pause(tmp_path / "forever.json", clock).set(None)
    assert Pause(tmp_path / "forever.json", clock).active()


def test_broken_pause_file_keeps_recording_off(tmp_path):
    path = tmp_path / "pause.json"
    path.write_text("{not json", encoding="utf-8")
    assert Pause(path).active()


def test_status_shows_paused_over_any_listener_state():
    status = Status()
    status.set_state(IDLE)
    status.pause.set(3600)
    snap = status.snapshot()
    assert snap["state"] == PAUSED
    assert tooltip(snap).startswith("Вера на паузе до ")
    status.pause.clear()
    assert status.snapshot()["state"] == IDLE


def test_menu_offers_durations_and_until_resumed():
    labels = [label for label, _ in CHOICES]
    assert "15 минут" in labels and "До снятия" in labels
    assert dict(CHOICES)["До снятия"] is None

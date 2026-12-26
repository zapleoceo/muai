"""«Экран»: выключен сам по себе, останавливается сразу и уступает человеку."""
from __future__ import annotations

import os
import re
import sys
import threading
import time
import tomllib
import types
from pathlib import Path

import pytest

from vera_listener import device, screen, tray
from vera_listener.pause import CHOICES
from vera_listener.status import Status

ROOT = Path(__file__).resolve().parents[1]
START = (500, 400)


class FakeDesktop:
    """Стол без Windows: ходы пишутся в список, `on_move` вмешивается между шагами."""

    def __init__(self) -> None:
        self.position = START
        self.tick = 0
        self.now = screen.IDLE_MS
        self.open = True
        self.pressed = False
        self.moves: list[tuple[int, int]] = []
        self.on_move = lambda: None
        self.place = lambda target: target

    def available(self) -> bool:
        return self.open

    def input_tick(self) -> int | None:
        return self.tick

    def now_tick(self) -> int:
        return self.now

    def button_down(self) -> bool:
        return self.pressed

    def cursor(self) -> tuple[int, int] | None:
        return self.position

    def move(self, target: tuple[int, int]) -> bool:
        self.moves.append(target)
        self.position = self.place(target)
        return True


class StepCancel:
    """Событие отмены, которое вместо ожидания шага вызывает `between`."""

    def __init__(self, between) -> None:
        self._between, self._set = between, False

    def set(self) -> None:
        self._set = True

    def is_set(self) -> bool:
        return self._set

    def wait(self, _timeout: float) -> bool:
        self._between()
        return self._set


def enabled(desktop: FakeDesktop, between=lambda: None) -> screen.Screen:
    item = screen.Screen(desktop)
    item.set_enabled(True)
    item._cancel = StepCancel(between)
    return item


def test_off_by_default_and_does_nothing():
    desktop = FakeDesktop()
    item = screen.Screen(desktop)
    item.poll()
    assert item.enabled is False
    assert desktop.moves == []


def test_idle_minute_moves_and_returns_to_the_start():
    desktop = FakeDesktop()
    enabled(desktop).poll()
    assert len(desktop.moves) == len(screen.PATH)
    assert desktop.position == START


def test_next_movement_waits_for_its_turn():
    desktop = FakeDesktop()
    item = enabled(desktop)
    item.poll()
    item.poll()
    assert len(desktop.moves) == len(screen.PATH)


@pytest.mark.parametrize("change", [
    {"now": screen.IDLE_MS - 1}, {"tick": None}, {"open": False},
    {"pressed": True}, {"position": None},
])
def test_no_movement_without_a_free_idle_desktop(change):
    desktop = FakeDesktop()
    vars(desktop).update(change)
    enabled(desktop).poll()
    assert desktop.moves == []


def test_idle_time_survives_the_tick_counter_wrap():
    desktop = FakeDesktop()
    desktop.tick, desktop.now = 0xFFFFFFFF, 10
    enabled(desktop).poll()
    assert desktop.moves == []


@pytest.mark.parametrize("change", [
    {"position": (10, 10)}, {"tick": 5}, {"tick": None}, {"pressed": True}, {"open": False},
])
def test_person_or_lock_stops_the_movement_midway(change):
    """Мышь, клавиша, зажатая кнопка, блокировка: следующего шага уже нет."""
    desktop = FakeDesktop()
    enabled(desktop, lambda: vars(desktop).update(change)).poll()
    assert len(desktop.moves) == 1


def test_switching_off_midway_stops_at_once():
    desktop = FakeDesktop()
    item = enabled(desktop, lambda: item.set_enabled(False))
    item.poll()
    item.poll()
    assert item.enabled is False
    assert len(desktop.moves) == 1


def test_off_and_on_again_does_not_revive_the_old_movement():
    desktop = FakeDesktop()

    def toggle() -> None:
        item.set_enabled(False)
        item.set_enabled(True)

    item = enabled(desktop, toggle)
    item.poll()
    assert len(desktop.moves) == 1


def test_screen_edge_ends_the_movement():
    desktop = FakeDesktop()
    desktop.place = lambda target: (target[0], min(target[1], START[1]))
    enabled(desktop).poll()
    assert len(desktop.moves) == 1
    assert desktop.position == START


def test_scaling_by_one_pixel_is_not_a_person():
    desktop = FakeDesktop()
    desktop.place = lambda target: (target[0], target[1] + (target != START))
    enabled(desktop).poll()
    assert desktop.position == START


def test_only_the_cursor_is_ever_touched():
    """Ни нажатий, ни клавиш, ни настроек Windows или питания."""
    source = "".join((ROOT / "src/vera_listener" / name).read_text(encoding="utf-8")
                     for name in ("screen.py", "windesktop.py"))
    called = set(re.findall(r"self\._(?:user|kernel|wts)\.(\w+)\(", source))
    assert called == {
        "CloseDesktop", "GetAsyncKeyState", "GetCursorPos", "GetLastInputInfo",
        "GetTickCount", "GetUserObjectInformationW", "OpenInputDesktop", "SetCursorPos",
        "WTSFreeMemory", "WTSQuerySessionInformationW"}


def test_missing_windows_function_only_hides_the_item(monkeypatch):
    broken = types.ModuleType("vera_listener.windesktop")

    def desktop():
        raise OSError("нет библиотеки")

    broken.Desktop = desktop
    monkeypatch.setitem(sys.modules, "vera_listener.windesktop", broken)
    monkeypatch.setattr(screen, "os", types.SimpleNamespace(name="nt"))
    assert screen.create() is None


def test_version_is_the_same_in_the_package_and_in_the_signal():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == device.VERSION


class FakeMenuItem:
    def __init__(self, text, action, checked=None, **_options) -> None:
        self.text, self.action, self.checked = text, action, checked


class FakeMenu(tuple):
    SEPARATOR = FakeMenuItem("-", None)

    def __new__(cls, *items):
        return super().__new__(cls, items)


def run_tray(monkeypatch, tmp_path, item, use) -> list[str]:
    """Поднять трей с подставным pystray; `use(menu)` — то, что делает человек."""
    calls: list[str] = []

    class Icon:
        def __init__(self, *_args) -> None:
            self.menu = FakeMenu()

        def run(self) -> None:
            use({entry.text: entry for entry in self.menu if entry.text != "-"})

        def stop(self) -> None:
            calls.append("stop")

    pystray = types.ModuleType("pystray")
    pystray.Icon, pystray.Menu, pystray.MenuItem = Icon, FakeMenu, FakeMenuItem
    pil = types.ModuleType("PIL")
    pil.Image = types.ModuleType("PIL.Image")
    monkeypatch.setitem(sys.modules, "pystray", pystray)
    monkeypatch.setitem(sys.modules, "PIL", pil)
    monkeypatch.setattr(tray, "_icon_image", lambda _state: None)
    monkeypatch.setattr(screen, "create", lambda: item)

    def quit_listener() -> None:
        calls.append(f"quit screen={item is not None and item.enabled}")

    assert tray.run(Status(), log_file=tmp_path / "l.log", queue_dir=tmp_path,
                    on_quit=quit_listener)
    return calls


def test_tray_item_toggles_and_exit_switches_it_off_first(monkeypatch, tmp_path):
    item = screen.Screen(FakeDesktop())

    def use(menu) -> None:
        entry = menu["Экран"]
        assert entry.checked(entry) is False
        entry.action()
        assert entry.checked(entry) is True
        entry.action()
        assert entry.checked(entry) is False
        entry.action()
        menu["Выход"].action()

    assert run_tray(monkeypatch, tmp_path, item, use) == ["quit screen=False", "stop"]


def test_tray_closing_by_itself_switches_it_off(monkeypatch, tmp_path):
    item = screen.Screen(FakeDesktop())
    run_tray(monkeypatch, tmp_path, item, lambda menu: menu["Экран"].action())
    assert item.enabled is False


def test_other_tray_items_are_unchanged(monkeypatch, tmp_path):
    seen: list[str] = []

    def use(menu) -> None:
        seen.extend(text for text in menu if isinstance(text, str))
        assert [entry.text for entry in menu["Пауза"].action] == [label for label, _ in CHOICES]

    run_tray(monkeypatch, tmp_path, None, use)
    assert seen == ["Пауза", "Продолжить слушать", "Открыть лог", "Открыть очередь", "Выход"]


def test_failure_switches_the_item_off_and_keeps_the_tray(monkeypatch, tmp_path):
    item = screen.Screen(FakeDesktop())
    failed = threading.Event()

    def broken_poll() -> None:
        failed.set()
        raise OSError("сбой")

    item.poll = broken_poll
    monkeypatch.setattr(tray, "REFRESH_S", 0.001)

    def use(menu) -> None:
        menu["Экран"].action()
        assert failed.wait(5)
        for _ in range(500):
            if not item.enabled:
                break
            time.sleep(0.01)
        assert item.enabled is False

    run_tray(monkeypatch, tmp_path, item, use)


@pytest.mark.skipif(sys.platform != "win32" or not os.environ.get("CI"),
                    reason="настоящий курсор двигаем только на сборочной Windows")
def test_real_windows_calls(monkeypatch):
    item = screen.create()
    assert item is not None and item.enabled is False
    desktop = item._desktop
    assert desktop.input_tick() is not None
    assert desktop.now_tick() > 0
    assert desktop.button_down() is False
    start, available = desktop.cursor(), desktop.available()
    print(f"стол доступен: {available}, курсор: {start}")
    assert available, "на сборочной машине ожидается открытый рабочий стол"
    assert desktop.move((300, 300))
    monkeypatch.setattr(screen, "IDLE_MS", 0)
    moves: list[tuple[int, int]] = []
    real_move = desktop.move
    monkeypatch.setattr(desktop, "move", lambda target: moves.append(target) or real_move(target))
    item.set_enabled(True)
    item.poll()
    item.set_enabled(False)
    assert len(moves) == len(screen.PATH)
    assert desktop.cursor() == (300, 300)

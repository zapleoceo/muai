"""Разбор app.py на модули не меняет слушателя снаружи.

Держит три вещи: набор методов `Listener` и констант прежний, у каждой
константы один дом (состояние не раздвоено), порядок запуска и остановки
потоков прежний. Плюс — подмены в тестах бьют туда, где имя читается: метод
ищет глобальное имя в своём модуле, и подмена в чужом прошла бы вхолостую.
"""
from __future__ import annotations

import importlib
import queue
import threading
from types import SimpleNamespace

import pytest

import vera_listener.lifecycle as lifecycle_mod
from vera_listener import __main__ as entry
from vera_listener.app import Listener
from vera_listener.config import Config

#: Методы `Listener` до разбора app.py — все 28, и ни одного нового.
METHODS = {
    "run", "start_worker", "requeue_failed", "stop", "_drain", "_pump",
    "_hold_paused", "_tick_idle", "_report_capture", "_ensure_open", "_deliver",
    "_replay_preroll", "_record", "_queue_chunk", "_system_confirmed",
    "_flush_held", "_finish", "_wall", "_transcribe_into", "_name_speakers",
    "_work", "_tick_watches", "_close_watch", "_log_diagnostics", "_run_job",
    "_close_session", "_send", "_note_rejected_sessions",
}
#: Константы бывшего app.py: модуль, где они теперь живут, и прежнее значение.
CONSTANTS = {
    "CONTEXT_POLL_S": ("pump", 2.0),
    "DEAF_AFTER_TICKS": ("pump", 3),
    "CAPTURE_REPORT_S": ("pump", 60.0),
    "HOLD_MAX_S": ("app", 600.0),
    "STOP_DRAIN_S": ("lifecycle", 5.0),
    "PUMP_EXIT_S": ("lifecycle", 2.0),
    "STOP_JOB": ("lifecycle", ("stop",)),
    "SESSIONS_REJECTED": ("menu_lines", "sessions_rejected"),
    "FAILED_UNKNOWN": ("menu_lines", "sessions_failed_unknown"),
}
SPLIT = ("app", "lifecycle", "pump", "recording", "command_flow", "recognition",
         "speaker_names", "sending", "menu_lines")
#: Что подменяют тесты слушателя: метод, имя, модуль подмены.
PATCHED = [
    ("_close_session", "judge", "recognition"),         # test_command_outbox
    ("_pump", "active_audio_app", "pump"),              # test_context_poll
    ("_pump", "foreground_window_title", "pump"),
    ("_pump", "time", "pump"),
    ("stop", "STOP_DRAIN_S", "lifecycle"),              # test_no_loss
    ("_work", "STOP_JOB", "recognition"),
]


def _module(name: str):
    return importlib.import_module(f"vera_listener.{name}")


def _listener(tmp_path) -> Listener:
    return Listener(Config(root=tmp_path, internal_secret="x"))


def test_methods_are_the_same_set():
    own = {name for name in dir(Listener)
           if not name.startswith("__") and callable(getattr(Listener, name))}
    assert own == METHODS


def test_entry_point_builds_the_same_listener():
    assert entry.Listener is Listener


@pytest.mark.parametrize("name", sorted(CONSTANTS))
def test_constant_has_one_home_and_the_old_value(name):
    home, value = CONSTANTS[name]
    assert getattr(_module(home), name) == value
    for other in SPLIT:
        seen = vars(_module(other)).get(name)
        assert seen is None or seen is getattr(_module(home), name), other


@pytest.mark.parametrize(("method", "name", "module"), PATCHED)
def test_patches_land_where_the_name_is_read(method, name, module):
    assert getattr(Listener, method).__globals__ is vars(_module(module))
    assert name in vars(_module(module))


def test_start_order_is_unchanged(tmp_path, monkeypatch):
    listener = _listener(tmp_path)
    steps: list[str] = []
    threads: dict[str, SimpleNamespace] = {}

    class FakeThread:
        def __init__(self, target=None, args=(), kwargs=None, name=None, daemon=None):
            self.spec = SimpleNamespace(target=target, args=args, daemon=daemon)
            self.name = name

        def start(self):
            threads[self.name] = self.spec
            steps.append(f"thread:{self.name}")

    monkeypatch.setattr(lifecycle_mod, "threading", SimpleNamespace(
        Thread=FakeThread, current_thread=threading.current_thread))
    listener.outbox.recover = lambda: steps.append("recover")
    listener.requeue_failed = lambda: steps.append("requeue")
    listener.capture.start = lambda: steps.append("capture")
    listener._pump = lambda: steps.append("pump")
    listener.stop = lambda: steps.append(
        "stop:pumped" if listener._pumped.is_set() else "stop")

    listener.run()

    assert steps == ["recover", "requeue", "capture", "thread:device-status",
                     "thread:stt", "thread:sender", "thread:commands", "pump",
                     "stop:pumped"]
    assert all(spec.daemon for spec in threads.values())
    assert threads["stt"].target == listener._work
    assert threads["sender"].target == listener._send
    assert threads["commands"].target == listener.commands.run
    assert threads["commands"].args == (listener._stop,)
    assert listener._pump_thread is threading.current_thread()


def test_stop_order_is_unchanged(tmp_path):
    listener = _listener(tmp_path)
    steps: list[str] = []

    class Jobs(queue.Queue):
        def put(self, item, block=True, timeout=None):
            steps.append("stop_job" if item is lifecycle_mod.STOP_JOB else "job")
            super().put(item, block, timeout)

    listener.jobs = Jobs()
    listener.segmenter.flush = lambda _now: "closed"
    listener._finish = lambda closed: steps.append(f"finish:{closed}")
    listener.capture.stop = lambda: steps.append("capture.stop")
    listener._drain = lambda limit_s: steps.append(f"drain:{limit_s}")

    listener.stop()
    listener.stop()                                   # второй вызов — ничего

    assert listener._stop.is_set()
    assert steps == ["finish:closed", "stop_job", "capture.stop",
                     f"drain:{lifecycle_mod.STOP_DRAIN_S}"]

"""Пульт, этап 8: голосовой цикл бота разделён по модулям, набор внешних функций и их параметры прежние."""
import importlib
import inspect
import re
from pathlib import Path

VERA3 = Path(__file__).resolve().parents[2]
SERVICE = VERA3 / "services" / "bot-telegram"
PACKAGE = "bot_telegram"
# Внешние функции прежнего `voice_worker.py` (333 строки): модуль → имя → параметры.
FUNCTIONS = {
    "voice_worker": {
        "run_forever": ["send", "owner_id"],
    },
    "voice_step": {
        "process_one": ["send", "owner_id", "resolving"],
    },
    "voice_open": {
        "open_and_notify": ["send", "row", "now", "owner_id"],
    },
    "voice_failures": {
        "notify_failed": ["send"],
    },
    "voice_texts": {
        "stale_text": ["row", "age"],
        "say": ["send", "text"],
        "ack_text": ["instruction"],
        "failed_text": ["instruction"],
        "request_line": ["row"],
    },
}
PRIVATE = {
    "voice_step": {"_resolve", "_reason"},
    "voice_open": {"_ms"},
    "voice_texts": {"_short", "_quote"},
}
CONSTANTS = {
    "voice_worker": {"POLL_S", "REVIVE_EVERY_S"},
    "voice_step": {"HELP_TO_OPEN", "MAX_AGE"},
    "voice_texts": {"NOT_DONE_TEXT", "REPROMPT_TEXT"},
}
#: Имена, которые раньше были в `voice_worker`, а теперь живут только в своём модуле.
MOVED = {name for table in (FUNCTIONS, PRIVATE, CONSTANTS) for module, names in table.items()
         if module != "voice_worker" for name in names}
#: Чем пользуется сам цикл: только эти имена тесты подменяют в `voice_worker`.
LOOP_USES = {"process_one", "notify_failed", "revive_stale", "track_help", "deliver_notices"}


def _module(name):
    return importlib.import_module(f"{PACKAGE}.{name}")


def _own(module, private=False):
    return {name: list(inspect.signature(obj).parameters) for name, obj in vars(module).items()
            if inspect.isfunction(obj) and obj.__module__ == module.__name__
            and name.startswith("_") == private and not name.startswith("__")}


def test_every_external_function_kept_its_place_and_parameters():
    for name, expected in FUNCTIONS.items():
        assert _own(_module(name)) == expected, name
    names = [function for functions in FUNCTIONS.values() for function in functions]
    assert len(names) == len(set(names)) == 9  # каждая функция ровно в одном модуле


def test_private_helpers_moved_with_their_callers():
    for name, expected in PRIVATE.items():
        assert set(_own(_module(name), private=True)) == expected, name
    assert _own(_module("voice_worker"), private=True) == {}
    assert _own(_module("voice_failures"), private=True) == {}


def test_constants_moved_with_their_functions():
    for name, expected in CONSTANTS.items():
        assert expected <= set(vars(_module(name))), name


def test_no_adapter_is_left_in_the_loop_module():
    """Перенесённое не досталось `voice_worker` даже импортом, кроме того, что зовёт цикл."""
    loop = vars(_module("voice_worker"))
    assert not (MOVED - LOOP_USES) & set(loop)
    assert loop["process_one"] is _module("voice_step").process_one
    assert loop["notify_failed"] is _module("voice_failures").notify_failed


def test_each_module_is_short():
    for name in FUNCTIONS:
        path = Path(_module(name).__file__)
        assert len(path.read_text(encoding="utf8").splitlines()) <= 200, name


def test_log_keeps_the_old_logger_name():
    for name in ("voice_worker", "voice_step", "voice_open"):
        assert _module(name).log.name == "bot_telegram.voice_worker", name


def test_no_import_cycle_between_the_parts():
    order = ["voice_texts", "voice_open", "voice_failures", "voice_step", "voice_worker"]
    pattern = re.compile(r"^from bot_telegram\.(voice_\w+) import", re.M)
    for position, name in enumerate(order):
        text = Path(_module(name).__file__).read_text(encoding="utf8")
        assert set(pattern.findall(text)) <= set(order[:position]), name


def test_new_modules_are_in_the_service_image():
    dockerfile = (SERVICE / "Dockerfile").read_text(encoding="utf8")
    assert "COPY services/bot-telegram/src/ ./src/" in dockerfile
    assert 'packages = ["src/bot_telegram"]' in (SERVICE / "pyproject.toml").read_text(encoding="utf8")
    source = SERVICE / "src" / PACKAGE
    for name in FUNCTIONS:
        assert (source / f"{name}.py").is_file(), name
        assert Path(_module(name).__file__).name == f"{name}.py"

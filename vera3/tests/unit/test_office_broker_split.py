"""Разделение broker_adapter.py и broker_scale.py (Пульт, этап 8): набор функций, классов, методов и
умолчаний прежний, каждая функция живёт в одном месте, модули не длиннее 200 строк."""
from __future__ import annotations

import importlib
import inspect
from datetime import timedelta
from pathlib import Path
from types import ModuleType

import pytest

PACKAGE = "vera_shared.office.executors"
EXECUTOR = ("broker_adapter", "broker_executor_state", "broker_account_report", "broker_hello",
            "broker_intake")
SCALE = ("broker_scale", "broker_scale_settings", "broker_scale_host", "broker_scale_plan")

#: функции и классы уровня файла, что были в broker_adapter.py до разделения
ADAPTER_BEFORE = {"account_key", "account_limits", "limits_source", "account_profile",
                  "BrokerExecutor"}
#: части BrokerExecutor: новых функций в них нет, только перенесённые методы
PARTS = {"ExecutorState", "AccountReports", "HelloCycle", "TaskIntake"}
#: функции и классы уровня файла, что были в broker_scale.py до разделения
SCALE_BEFORE = {"_positive", "parse_max", "parse_run_quota", "ScaleSettings", "configured_settings",
                "HostSample", "_meminfo", "_psi_some", "parse_host", "read_host", "HostView",
                "HostHistory", "host_room", "ScalePlan", "Scaled", "plan_for", "ScaleBoard"}
EXECUTOR_METHODS = {
    "_seen", "principal", "login", "static_parallel", "active", "last_capacity", "capacity_at",
    "last_account", "parallel", "_full", "_resumes", "_admission", "register", "_hello",
    "_hello_parallel", "sync_account", "_store_account", "_held", "_free", "_paused", "_projects",
    "_refresh_claim", "tick", "_adopt", "_save_pauses", "_answer", "_decline", "consider", "_pick",
    "_submit", "_recheck", "pump", "stop"}
BOARD_METHODS = {"mode", "gated", "join", "leave", "sample", "refresh", "_read_load", "plan",
                 "_plan", "limit", "_remember", "flush_log", "resumes", "admission", "confirm"}
#: (модуль, имя) → прежнее значение предела или умолчания
CONSTANTS = {
    ("broker_executor_state", "CLAIM_EVERY_S"): 10.0,
    ("broker_intake", "PICK_EVERY_S"): 15.0,
    ("broker_account_report", "ACCOUNT_REPORT_EVERY_S"): 30 * 60.0,
    ("broker_account_report", "STORE_EVERY_S"): 20.0,
    ("broker_account_report", "LIMITS_SOURCE"): "broker_spend",
    ("broker_account_report", "UNKNOWN_SOURCES"): {
        "login_unconfirmed": "broker_login", "not_measured": "broker_unread",
        "provider_no_data": "broker_no_data"},
    ("broker_hello", "MACHINE"): "server",
    ("broker_hello", "HELLO_PARALLEL_MAX"): 16,
    ("broker_scale_settings", "MODE_ENV"): "OFFICE_BROKER_AUTOSCALE",
    ("broker_scale_settings", "MAX_ENV"): "OFFICE_BROKER_SCALE_MAX",
    ("broker_scale_settings", "RUN_QUOTA_ENV"): "OFFICE_BROKER_RUN_QUOTA",
    ("broker_scale_settings", "RUN_PEAK_ENV"): "OFFICE_BROKER_RUN_PEAK_MB",
    ("broker_scale_settings", "RESERVE_ENV"): "OFFICE_BROKER_HOST_RESERVE_MB",
    ("broker_scale_settings", "DEFAULT_MAX"): 4,
    ("broker_scale_settings", "HARD_MAX"): 10,
    ("broker_scale_settings", "DEFAULT_RUN_QUOTA"): {"5h": 10.0, "week": 2.0},
    ("broker_scale_settings", "DEFAULT_RUN_PEAK_MB"): 1024,
    ("broker_scale_settings", "DEFAULT_RESERVE_MB"): 1024,
    ("broker_scale_host", "CPU_RESERVE"): 1,
    ("broker_scale_host", "SWAP_MAX_SHARE"): 0.6,
    ("broker_scale_host", "SWAP_GROWTH_MB"): 256,
    ("broker_scale_host", "PSI_MEMORY_MAX"): 10.0,
    ("broker_scale_host", "HOST_WINDOW"): timedelta(minutes=15),
    ("broker_scale_host", "MIN_SAMPLES"): 3,
    ("broker_scale_host", "MIN_SPAN"): timedelta(minutes=2),
    ("broker_scale_host", "HOST_FRESH"): timedelta(minutes=2),
    ("broker_scale", "SAMPLE_EVERY_S"): 30.0,
    ("broker_scale", "LOAD_EVERY_S"): 10.0,
}


def _module(name: str) -> ModuleType:
    return importlib.import_module(f"{PACKAGE}.{name}")


def _defined(names: tuple[str, ...]) -> list[str]:
    """Функции и классы, определённые в самих модулях (не импортированные), с повторами."""
    found = []
    for name in names:
        module = _module(name)
        found += [key for key, value in vars(module).items()
                  if (inspect.isfunction(value) or inspect.isclass(value))
                  and value.__module__ == module.__name__]
    return found


def test_the_same_functions_and_classes_each_in_one_place() -> None:
    executor, scale = _defined(EXECUTOR), _defined(SCALE)
    assert len(executor) == len(set(executor)) and len(scale) == len(set(scale))
    assert set(executor) == ADAPTER_BEFORE | PARTS
    assert set(scale) == SCALE_BEFORE


def test_the_executor_keeps_every_method_and_defines_each_once() -> None:
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.executors.broker_scale import ScaleBoard

    parts = BrokerExecutor.__mro__[:-1]
    assert {cls.__name__ for cls in parts} == PARTS | {"BrokerExecutor"}
    own = [key for cls in parts for key in vars(cls)
           if not (key.startswith("__") and key.endswith("__"))]
    assert len(own) == len(set(own)) and set(own) == EXECUTOR_METHODS
    board = {key for key in vars(ScaleBoard) if not (key.startswith("__") and key.endswith("__"))}
    assert board == BOARD_METHODS


@pytest.mark.parametrize(("where", "value"), list(CONSTANTS.items()))
def test_limits_and_defaults_stay_where_they_are_read(where, value) -> None:
    module, name = where
    assert getattr(_module(module), name) == value


def test_no_module_is_longer_than_200_lines() -> None:
    for name in EXECUTOR + SCALE:
        path = Path(inspect.getfile(_module(name)))
        assert len(path.read_text(encoding="utf-8").splitlines()) <= 200, path.name

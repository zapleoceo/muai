"""Кто исполнитель в пульте: по роду автора из журнала (079), по имени — только для старых строк.

Род здесь — только подпись для отображения: прав он не даёт и ни одну проверку доступа не решает."""
from __future__ import annotations

from datetime import timedelta

from vera_shared.room.source_kind import NOT_EXECUTOR_KINDS

KIND_WINDOW = timedelta(days=7)
# зарезервированные имена самой системы: не исполнители при любом роде
NOT_EXECUTORS = frozenset({"owner", "office_dashboard", "veranda_bot", "system", "pm"})
# ЗАПАСНОЙ ПУТЬ для имён без явного рода (строки до 079): угадывание по имени.
# Префикс только с дефисом, чтобы «smokey» или «e2eagent» остались исполнителями.
LEGACY_SERVICE_NAMES = frozenset({"e2e", "smoke", "watchdog"})
LEGACY_SERVICE_PREFIXES = ("e2e-", "smoke-", "watchdog-")


def is_executor(agent: str, kinds: frozenset[str] | None) -> bool:
    if agent in NOT_EXECUTORS:
        return False
    # Один принципал может и обслуживать, и работать: скрыт, только если ВСЕ его явные
    # роды за окно — service/test; хоть одно событие agent/human — исполнитель.
    if kinds:
        return not kinds <= NOT_EXECUTOR_KINDS
    name = agent.lower()
    return name not in LEGACY_SERVICE_NAMES and not name.startswith(LEGACY_SERVICE_PREFIXES)

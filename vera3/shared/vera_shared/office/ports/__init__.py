"""Порты ядра Офиса v2 (E0): узкие контракты, к которым подключаются адаптеры.

Ядро знает только эти протоколы; источники, исполнители, модели, раннеры агентов и
каналы уведомлений — адаптеры. Схема заморожена документом `docs/office-ports.md`;
менять её — отдельным PR с согласия обоих семейств.
"""
from __future__ import annotations

from vera_shared.office.ports.agent_runner import AgentRunner
from vera_shared.office.ports.executor import Executor
from vera_shared.office.ports.model_gateway import ModelGateway
from vera_shared.office.ports.notifier import Notifier
from vera_shared.office.ports.task_source import TaskSource

CONTRACT_VERSION = "e0-2"

__all__ = ["CONTRACT_VERSION", "AgentRunner", "Executor", "ModelGateway", "Notifier",
           "TaskSource"]

"""Вызов модели памяти: только очередь `memory_queue()`, без отката на общую capability.

Нет очереди, она выключена или не ответила — `LLMCallFailed`, вызывающий обходится без модели.
"""
from __future__ import annotations

import os
from typing import Any

from vera_shared.llm.client import LLMCallFailed, chat_async
from vera_shared.llm.queue_route import queue_usable

DEFAULT_QUEUE = "agent.memory"


def memory_queue() -> str:
    """Имя очереди Брокера для моделей памяти — из настроек сервиса."""
    return os.environ.get("MEMORY_AGENT_QUEUE", "").strip() or DEFAULT_QUEUE


def models_ready() -> bool:
    """`MEMORY_MODELS=on` и очередь памяти включена в `AGENT_QUEUES` и есть в Брокере."""
    return (os.environ.get("MEMORY_MODELS", "off").strip().lower() == "on"
            and queue_usable(memory_queue()))


async def memory_chat(messages: list[dict[str, Any]], **options: Any) -> tuple[str, dict[str, Any]]:
    """`chat_async` строго по очереди памяти; модели памяти выключены — вызова нет."""
    if not models_ready():
        raise LLMCallFailed(f"memory models are off or queue {memory_queue()} is not available")
    return await chat_async(messages=messages, capability="chat:smart", queue=memory_queue(),
                            require_queue=True, **options)

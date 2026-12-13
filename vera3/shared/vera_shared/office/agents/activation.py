"""Включение агента: модель и полоса заданий проверяются по каталогу брокера (Dot #8691).

Без каталога агента можно сохранить только выключенным. Каталог даёт `ModelGateway.catalog`
(адаптер AIbroker, B1 — поток SOL A); пока его нет, `current_catalog()` возвращает None.
"""
from __future__ import annotations

from collections.abc import Iterable

from vera_shared.office.agents.draft import InvalidDraft
from vera_shared.office.ports.model_gateway import ModelInfo

Catalog = tuple[ModelInfo, ...]


async def current_catalog() -> Catalog | None:
    return None


def check_activation(model: str, priorities: Iterable[str], catalog: Catalog | None) -> None:
    """Модель есть в каталоге, она подписочная, и каждая полоса заданий ей доступна."""
    if catalog is None:
        raise InvalidDraft("model catalog is unavailable: save the agent inactive")
    info = next((m for m in catalog if m.model == model), None)
    if info is None or not info.subscription:
        raise InvalidDraft(f"model {model!r} is not a subscription model of the broker catalog")
    missing = sorted(set(priorities) - set(info.lanes))
    if missing:
        raise InvalidDraft(f"model {model!r} has no lane {missing[0]!r}")

"""Извлечение связей не держит лишних сессий: одно имя ищется в базе один раз на событие.

Потолок одновременных разборов и срок — в test_relations_loop.py."""
from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_same_name_resolved_once_per_event(sqlite_db, monkeypatch):
    """Один человек обычно встречается в нескольких фактах подряд. Каждый
    resolve — своя сессия, поэтому в пределах события он должен искаться раз."""
    import json

    from vera_shared.graph import rel_extract as rx

    calls: list[str] = []

    async def _fake_resolve(name: str):
        calls.append(name)
        return 42

    monkeypatch.setattr(rx, "resolve_entity_exact", _fake_resolve)
    monkeypatch.setattr(rx, "upsert_relationship", lambda **kw: _true())
    monkeypatch.setattr(rx, "chat_async", _reply(json.dumps({"relationships": [
        {"subject": "Игорь", "predicate": "works_at", "object": "Sintegrum",
         "confidence": 0.8, "fact": "a"},
        {"subject": "Игорь", "predicate": "coworker_of", "object": "Олег",
         "confidence": 0.8, "fact": "b"},
    ]})))

    await rx.extract_and_store(1, "Игорь работает в Sintegrum вместе с Олегом, давно")

    assert calls.count("Игорь") == 1, f"повторный резолв: {calls}"
    assert sorted(set(calls)) == ["Sintegrum", "Игорь", "Олег"]


async def _true(**_kw) -> bool:
    return True


def _reply(payload: str):
    async def _call(**_kw):
        return payload, {}
    return _call

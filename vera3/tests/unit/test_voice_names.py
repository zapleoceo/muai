"""Справочник имён для выжимки разговоров."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from gateway import voice
from gateway.voice_distill import MAX_NAMES_CHARS, distill, names_block
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.graph.voice_names import MAX_NAME_CHARS, merge_names
from vera_shared.llm import fold as fold_mod


def test_terms_come_first_and_duplicates_drop():
    got = merge_names([" LAMAS ", ""], ["Анна  Петрова", "lamas", "x" * (MAX_NAME_CHARS + 1)])

    assert got == ["LAMAS", "Анна Петрова"]


def test_empty_reference_adds_nothing_to_the_prompt():
    assert names_block([]) == ""


def test_reference_is_capped():
    block = names_block([f"Имя{i:05d}" for i in range(2000)])

    assert len(block) < MAX_NAMES_CHARS + 600
    assert "Имя00000" in block


@pytest.mark.asyncio
async def test_names_reach_the_prompt():
    chat = AsyncMock(return_value=('{"summary": "s"}', {}))
    with patch.object(fold_mod, "chat_async", chat):
        await distill([{"at": 0, "stream": "mic", "text": "привет"}], app=None,
                      title=None, names=["Вадим {Кудрявцев}"])

    assert "Вадим {Кудрявцев}" in chat.call_args.kwargs["messages"][0]["content"]


@pytest.mark.asyncio
async def test_database_failure_leaves_the_reference_empty():
    with patch.object(voice, "load_voice_names",
                      AsyncMock(side_effect=SQLAlchemyError("down"))):
        assert await voice.name_reference() == []

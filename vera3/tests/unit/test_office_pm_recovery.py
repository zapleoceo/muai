"""Prompt-version guard for a Broker submission."""
from unittest.mock import AsyncMock

import pytest
from vera_shared.llm import agent_registry, broker_client
from vera_shared.llm.templates_dashboard import TEMPLATES

pytestmark = pytest.mark.asyncio


async def test_changed_prompt_between_reservation_and_post(sqlite_db, monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(broker_client, "_client", AsyncMock(return_value=client))
    await agent_registry.save_prompt("pm", "changed", 0)
    with pytest.raises(ValueError, match="changed before submission"):
        await broker_client.chat_async_via_broker(
            agent="pm", queue="agent.office.pm", require_queue=True, expected_prompt_version="0",
            messages=[{"role": "system", "content": TEMPLATES["pm"]}, {"role": "user", "content": "request"}])
    client.post.assert_not_called()

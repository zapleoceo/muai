"""Клиент к brain-search `/search` — один на шлюз и MCP-сервер.

Без `retrieve_only` brain-search зовёт брокерную LLM для `answer`, даже при
`use_agent=false` (пропускается только ReAct-цикл с инструментами). Этот
вызов получает остаток общего срока `SEARCH_DEADLINE_S` с текстовым фолбэком,
поэтому таймаут клиента выше срока сервера.

Кому `answer` не нужен, шлёт `retrieve_only`: замер 12.12.2026 на пяти запросах —
14-54с против 0.8-2.3с при тех же первых десяти результатах.
"""
from __future__ import annotations

import os
from typing import Any

import httpx

from vera_shared.redact_cut import mask_then_cut

#: Общий срок одного `/search`. Вместе с запасом клиента — меньше 100 с, на которых
#: Cloudflare перед шлюзом обрывает ответ без данных.
SEARCH_DEADLINE_S = float(os.environ.get("SEARCH_DEADLINE_S", "85"))
#: Клиент ждёт дольше сервера: иначе он уходит раньше готового ответа.
SEARCH_TIMEOUT_S = SEARCH_DEADLINE_S + 10


class SearchUnavailable(Exception):
    """brain-search недоступен или ответил ошибкой; `status` — для HTTP-слоя."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


async def search_brain(base_url: str, secret: str, q: str, limit: int = 15,
                       use_agent: bool = False,
                       filters: dict[str, Any] | None = None,
                       retrieve_only: bool = False,
                       memory_only: bool = False) -> dict[str, Any]:
    """`memory_only` — модель только по очереди памяти, при отказе `answer` пустой.
    `filters` — фильтр по людям/виду/периоду (`links.filters.to_dict`): сужает кандидатов
    ДО ранжирования."""
    url = f"{base_url}/search"
    body: dict[str, Any] = {"q": q, "limit": limit, "use_agent": use_agent}
    if filters:
        body["filters"] = filters
    if retrieve_only:
        body["retrieve_only"] = True
    if memory_only:
        body["memory_only"] = True
    try:
        async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT_S) as c:
            r = await c.post(url, json=body, headers={"X-Internal-Secret": secret})
    except httpx.HTTPError as e:
        raise SearchUnavailable(502, f"brain-search unreachable: {e}") from e

    if r.status_code >= 400:
        raise SearchUnavailable(r.status_code, f"brain-search error: {mask_then_cut(r.text, 300)}")
    return r.json()

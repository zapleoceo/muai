"""Клиент ушёл — работа над его запросом отменяется, а не тратит вызовы модели дальше."""
from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

from fastapi import HTTPException, Request

T = TypeVar("T")


async def cancel_on_disconnect(request: Request, work: Coroutine[Any, Any, T]) -> T:
    """Тело запроса уже прочитано, поэтому следующее сообщение `receive` — только обрыв."""
    task = asyncio.create_task(work)
    gone = asyncio.create_task(request.receive())
    try:
        await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise HTTPException(499, "client closed request")
        return task.result()
    finally:
        task.cancel()
        gone.cancel()
        await asyncio.gather(task, gone, return_exceptions=True)

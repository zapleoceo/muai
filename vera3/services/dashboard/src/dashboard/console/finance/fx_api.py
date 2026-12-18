"""GET /console/api/finance/fx — сегодняшний курс с источником и временем."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from dashboard.console.finance import fx_repo, ledger

router = APIRouter()
Code = Annotated[str, Query(pattern=r"^[A-Za-z0-9]{2,16}$")]


@router.get("/fx")
async def get_rate(base: Code, quote: Code) -> dict:
    return await fx_repo.lookup(ledger.today(), base, quote)

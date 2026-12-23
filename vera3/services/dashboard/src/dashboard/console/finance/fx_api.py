"""GET /console/api/finance/fx — текущий курс с источником, временем котировки и признаком «не обновился»."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from dashboard.console.finance import fx_repo

router = APIRouter()
Code = Annotated[str, Query(pattern=r"^[A-Za-z0-9]{2,16}$")]


@router.get("/fx")
async def get_rate(base: Code, quote: Code) -> dict:
    return await fx_repo.lookup(base, quote)

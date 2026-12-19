"""GET /console/api/finance/financier — карточка Финансиста для экрана «Агенты». Только чтение."""
from __future__ import annotations

from fastapi import APIRouter
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier.card import FinancierCard, financier_card

router = APIRouter()


@router.get("/financier")
async def get_financier() -> FinancierCard:
    return await financier_card(utc_naive_now())

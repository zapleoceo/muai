"""Owner console: the Broker price table («Прайс»). Edits are versioned and audited in AIbroker."""
from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from dashboard.console import broker_keys, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_PRICES = "/management/prices"
_Name = Annotated[str, Path(pattern=r"^[a-z0-9._-]{1,120}$")]


class _Price(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    provider: str
    model: str
    variant: str
    unit: str
    usd_per_unit: float | None
    source: str
    note: str
    effective_date: str | None
    version: str = Field(pattern=broker_keys._VERSION)
    settled_jobs: int | None = None


class _PriceChange(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    version: str = Field(pattern=broker_keys._VERSION)
    usd_per_unit: float | None = Field(default=None, ge=0, le=1_000_000)
    source: str = Field(default="", max_length=2000)
    note: str = Field(default="", max_length=500)
    effective_date: date | None = None
    confirm_clear: bool = False


@router.get("/prices")
async def broker_prices() -> list[_Price]:
    return await broker_keys._keys_call("GET", _PRICES, TypeAdapter(list[_Price]))


@router.post("/prices/{provider}/{model}/{variant}", dependencies=[Depends(require_same_origin)])
async def broker_price_update(provider: _Name, model: _Name, variant: _Name, body: _PriceChange) -> _Price:
    data = body.model_dump(mode="json", exclude_unset=True)
    if not data.keys() - {"version", "confirm_clear"}:
        raise HTTPException(422, "Нет изменений.")
    return await broker_keys._keys_call("PATCH", f"{_PRICES}/{provider}/{model}/{variant}",
                                        TypeAdapter(_Price), json=data)

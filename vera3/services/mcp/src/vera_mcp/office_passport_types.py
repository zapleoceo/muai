"""Типы паспорта исполнителя v3 (T1 §6.1): что сессия сообщает о себе в hello и report."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field
from vera_shared.office.registry.passport import Profile

Text = Annotated[str, Field(max_length=128)]


class Hardware(BaseModel):
    name: Text | None = None
    os: Text | None = None
    cpu: Text | None = None
    ram_gb: float | None = None
    gpu: Text | None = None
    npu: Text | None = None


class ModelClaim(BaseModel):
    declared: Text
    effort: Annotated[str, Field(max_length=32)] | None = None


class AccountClaim(BaseModel):
    """label — email аккаунта провайдера, как его видит сама сессия."""
    provider: Annotated[str, Field(max_length=32)] | None = None
    label: Text


class LimitWindow(BaseModel):
    """Окно лимита из get_usage: plan.windows[].label/percentUsed/resetsAt."""
    window: Text
    percent_used: float | None = None
    resets_at: datetime | None = None
    measured_at: datetime | None = None


class WorkItem(BaseModel):
    task_id: Annotated[str, Field(max_length=128)]
    subagents: Annotated[int, Field(ge=0)] = 0


LimitsSource = Literal["get_usage", "broker_spend", "unknown"]


def _dump(value: BaseModel | None) -> dict[str, Any] | None:
    return value.model_dump(mode="json", exclude_none=True) if value is not None else None


def profile_of(model: ModelClaim | None, plan: str | None, account: AccountClaim | None,
               hardware: Hardware | None) -> Profile:
    return Profile(model=_dump(model), plan=plan,
                   account_label=account.label if account else None,
                   account_provider=account.provider if account else None,
                   hardware=_dump(hardware))


def limits_of(windows: list[LimitWindow] | None) -> list[dict[str, Any]] | None:
    return [w.model_dump(mode="json") for w in windows] if windows is not None else None

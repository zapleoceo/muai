"""Read the Office dispatcher's current Broker route without loading the agent roster."""
from __future__ import annotations

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

from dashboard.console import broker_queues
from dashboard.console.agents_dispatcher import dispatcher_runtime

RouteStatus = Literal["dispatcher_unavailable", "no_queue", "broker_unavailable", "missing", "inactive", "active"]


class RouteStep(BaseModel):
    provider: str = Field(min_length=1, max_length=50)
    model: str | None = Field(default=None, max_length=120)
    tier: Literal["free", "paid"] | None = None
    follow_latest: bool = Field(default=False, strict=True)


class OfficeDispatcherRoute(BaseModel):
    status: RouteStatus
    mode: str = "unknown"
    alive: bool | None = None
    queue: str | None = None
    version: int | None = None
    steps: list[RouteStep] = Field(default_factory=list)


class _Version(BaseModel):
    version: int = Field(ge=0)
    status: str
    steps: list[RouteStep] = Field(min_length=1, max_length=20)


def _broker_route(data: object, office: OfficeDispatcherRoute) -> OfficeDispatcherRoute:
    if not isinstance(data, dict) or data.get("name") != office.queue or "active_version" not in data:
        return office
    active = data["active_version"]
    if active is None:
        return office.model_copy(update={"status": "inactive"})
    versions = data.get("versions")
    if type(active) is not int or not isinstance(versions, list):
        return office
    version = next((item for item in versions if isinstance(item, dict) and item.get("version") == active), None)
    try:
        version = _Version.model_validate(version)
    except ValidationError:
        return office
    if version.status not in ("active", "builtin"):
        return office
    return office.model_copy(update={"status": "active", "version": version.version, "steps": version.steps})


async def office_dispatcher_route() -> OfficeDispatcherRoute:
    try:
        async with get_session() as db:
            runtime = await dispatcher_runtime(db, utc_naive_now())
    except SQLAlchemyError:
        return OfficeDispatcherRoute(status="dispatcher_unavailable")
    office = OfficeDispatcherRoute(status="no_queue", mode=runtime.get("mode", "unknown"),
                                   alive=runtime.get("alive"), queue=runtime.get("queue_name"))
    if not office.queue:
        return office
    office.status = "broker_unavailable"
    try:
        return _broker_route(await broker_queues.queue_detail(office.queue), office)
    except HTTPException as error:
        return office.model_copy(update={"status": "missing"}) if error.status_code == 404 else office

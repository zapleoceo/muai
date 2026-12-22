"""Owner console to the Broker model list: add, probe, switch on and off, add a provider.

Same facade rules as broker_management: the owner session only, the management key stays on the
server. The Broker validates; its English refusals are turned into words for the owner.
"""
from __future__ import annotations

from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from dashboard.console import broker_management, session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker/models",
                   dependencies=[Depends(session.require_console)])
_WRITE = [Depends(require_same_origin)]
_ProviderName = Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{1,39}$")]
_UNAVAILABLE = "Брокер сейчас недоступен. Попробуйте позже."
_NOT_CONNECTED = "Управление моделями ещё не подключено на сервере пульта."
_REFUSED = "Брокер не разрешил это действие: у пульта нет права управлять моделями."
_REASONS = (
    ("already in the list", "Такая модель уже есть в списке."),
    ("has not passed a probe", "Модель ещё не прошла проверку. Нажмите «Проверить»: "
                               "после успеха она включится сама."),
    ("is built in", "Это название занято встроенным провайдером. Выберите другое."),
    ("Unknown provider", "Этот провайдер не принимает новые модели."),
    ("Invalid model name", "Название модели не подходит. Скопируйте его у провайдера."),
    ("vision also needs text", "Картинки возможны только вместе с текстом."),
    ("Tick text or embeddings", "Отметьте «Тексты» или «Векторы для поиска»."),
    ("answers with text", "Модель по подписке отвечает только текстом."),
    ("no price per token", "У модели по подписке нет цены за токены."),
    ("not a plain price", "Для этой модели цену за токены задать нельзя."),
    ("can be probed", "Проверить можно только текстовые модели и модели векторов."),
    ("base_url", "Нужен адрес сайта, начинающийся с https://, без логина, ключа и параметров."),
    ("no saved key", "Выбранный ключ не найден. Обновите список."),
    ("Model not found", "Модель не найдена. Обновите список."),
)


class _Price(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    input_usd_per_mtok: float = Field(ge=0, le=100_000)
    output_usd_per_mtok: float = Field(ge=0, le=100_000)
    cache_read_usd_per_mtok: float | None = Field(default=None, ge=0, le=100_000)


class _Abilities(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: bool
    vision: bool
    tools: bool
    embeddings: bool
    context_tokens: int | None = Field(default=None, ge=256, le=100_000_000)


class _Add(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(min_length=1, max_length=50)
    model: str = Field(min_length=3, max_length=160)
    price: _Price | None = None
    abilities: _Abilities
    note: str = Field(default="", max_length=500)


class _Edit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=3, max_length=160)
    enabled: bool | None = None
    price: _Price | None = None
    abilities: _Abilities | None = None


class _Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=3, max_length=160)


class _Provider(BaseModel):
    """`key_id` points at a key saved in the Broker; the key itself never passes through here."""
    model_config = ConfigDict(extra="forbid")
    base_url: str = Field(min_length=12, max_length=300)
    key_id: int = Field(gt=0, le=2**63 - 1)


def _refusal(reply: httpx.Response) -> HTTPException:
    try:
        detail = str(reply.json()["detail"])
    except (ValueError, KeyError, TypeError):
        detail = ""
    status = reply.status_code
    for mark, text in _REASONS:
        if status in (404, 409, 422) and mark in detail:
            return HTTPException(status, text)
    if status == 403:
        return HTTPException(403, _REFUSED)
    if status == 422:
        return HTTPException(422, "Брокер не принял значения. Проверьте поля.")
    # A Broker 401 must not reach the browser: there it means the owner's own session ended.
    return HTTPException(503, _UNAVAILABLE)


async def _call(method: str, path: str, body: dict[str, Any] | None = None,
                *, probes: bool = False) -> dict[str, Any]:
    """`probes`: the Broker calls the model before answering; a slow answer is not a failure."""
    try:
        client = broker_management._client()
    except HTTPException:
        raise HTTPException(503, _NOT_CONNECTED) from None
    try:
        async with client:
            reply = await client.request(method, "/management/models" + path, json=body,
                                         timeout=httpx.Timeout(20 if probes else 15, connect=3))
    except httpx.ReadTimeout:
        if probes:
            # The browser gives up at 25 s; the Broker finishes the check and the list shows it.
            return {"pending": True}
        raise HTTPException(503, _UNAVAILABLE) from None
    except httpx.HTTPError:
        raise HTTPException(503, _UNAVAILABLE) from None
    if reply.status_code not in (200, 201):
        raise _refusal(reply)
    try:
        payload = reply.json()
    except ValueError:
        raise HTTPException(503, _UNAVAILABLE) from None
    if not isinstance(payload, dict):
        raise HTTPException(503, _UNAVAILABLE)
    return payload


@router.get("")
async def broker_model_list() -> dict[str, Any]:
    payload = await _call("GET", "")
    if not all(isinstance(payload.get(key), list) for key in ("models", "providers")):
        raise HTTPException(503, _UNAVAILABLE)
    return payload


@router.post("", dependencies=_WRITE)
async def add_broker_model(body: _Add) -> dict[str, Any]:
    return await _call("POST", "", body.model_dump(exclude_none=True), probes=True)


@router.post("/edit", dependencies=_WRITE)
async def edit_broker_model(body: _Edit) -> dict[str, Any]:
    return await _call("PATCH", "", body.model_dump(exclude_none=True))


@router.post("/probe", dependencies=_WRITE)
async def probe_broker_model(body: _Probe) -> dict[str, Any]:
    return await _call("POST", "/probe", body.model_dump(), probes=True)


@router.post("/providers/{name}", dependencies=_WRITE)
async def save_broker_provider(name: _ProviderName, body: _Provider) -> dict[str, Any]:
    return await _call("PUT", f"/providers/{name}", body.model_dump())

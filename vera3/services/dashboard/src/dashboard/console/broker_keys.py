"""Owner console: Broker provider keys (add, rotate, enable/disable, test, delete)."""
from __future__ import annotations

from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    ValidationError,
)

from dashboard.console import broker_management as management
from dashboard.console import session
from dashboard.console.actions import require_same_origin

router = APIRouter(prefix="/console/api/studio/broker", dependencies=[Depends(session.require_console)])
_VERSION = management._VERSION

# The secret travels browser → console → Broker once and is never read back: Broker
# returns no token field, and _Key drops anything it does not list.
_KEYS = "/management/keys"
_KEYS_UNAVAILABLE = ("Управление ключами недоступно. В AIbroker нужны разрешения "
                     "keys:read и keys:write для ключа пульта.")
_KEY_ERRORS = {
    403: "Ключу пульта не выдано право на ключи провайдеров.",
    404: "Ключ не найден. Обновите список.",
    409: "Ключ уже изменён или метка занята. Обновите список.",
    422: "Проверьте поля: провайдер, назначение, длину ключа и лимиты.",
}


class _Provider(BaseModel):
    model_config = ConfigDict(strict=True)
    provider: str
    paid: bool
    routed: bool
    scopes: list[str]
    models: dict[str, str]
    probe: bool
    needs_account_id: bool


class _Key(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    id: int = Field(gt=0)
    provider: str
    label: str
    tier: str
    scopes: list[str]
    is_active: bool
    is_alive: bool
    is_reserve: bool
    account_id: str | None
    daily_cost_cap_usd: float | None
    monthly_cost_cap_usd: float | None
    manual_req_limit: int | None
    manual_tok_limit: int | None
    manual_tok_in_limit: int | None
    manual_tok_out_limit: int | None
    daily_used: int
    daily_cost_used_usd: float
    monthly_cost_used_usd: float
    total_cost_usd: float
    error_count: int
    last_error: str | None
    cooldown_until: str | None
    last_used_at: str | None
    last_alive_check_at: str | None
    created_at: str | None
    version: str = Field(pattern=_VERSION)


class _Balance(BaseModel):
    scope: str
    available: float


class _Verdict(BaseModel):
    id: int
    verdict: str
    http_status: int
    hint: str
    balances: list[_Balance]


_Tier = Literal["free", "paid", "trial"]
_Scopes = Annotated[list[Annotated[str, Field(pattern=r"^llm:[a-z:_-]{1,40}$")]],
                    Field(min_length=1, max_length=20)]
_Cap = Annotated[float | None, Field(ge=0)]
_Count = Annotated[int | None, Field(gt=0, le=2**53)]


class _KeyFields(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    is_reserve: bool = False
    daily_cost_cap_usd: _Cap = None
    monthly_cost_cap_usd: _Cap = None
    manual_req_limit: _Count = None
    manual_tok_limit: _Count = None
    manual_tok_in_limit: _Count = None
    manual_tok_out_limit: _Count = None
    account_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class _NewKey(_KeyFields):
    provider: str = Field(pattern=r"^[a-z0-9_-]{1,50}$")
    label: str = Field(min_length=1, max_length=100)
    token: SecretStr = Field(min_length=8, max_length=4096)
    tier: _Tier = "free"
    scopes: _Scopes


class _KeyChange(_KeyFields):
    version: str = Field(pattern=_VERSION)
    label: str = Field(default="", min_length=1, max_length=100)
    tier: _Tier = "free"
    scopes: _Scopes = Field(default_factory=lambda: ["llm:chat"])
    is_active: bool = True
    token: SecretStr | None = Field(default=None, min_length=8, max_length=4096)
    confirm_clear: bool = False


class _Version(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: str = Field(pattern=_VERSION)


def _payload(body: BaseModel) -> dict:
    data = body.model_dump(exclude_unset=True)
    token = getattr(body, "token", None)
    if "token" in data:
        data["token"] = token.get_secret_value() if token is not None else None
    return data


async def _keys_call(method: str, path: str, adapter: TypeAdapter | None, *,
                     json: dict | None = None, params: dict | None = None):
    """One Broker call, no retry. Upstream text is never relayed: it could quote the request."""
    try:
        async with management._client() as client:
            reply = await client.request(method, path, json=json, params=params)
    except httpx.HTTPError:
        raise HTTPException(503, "Брокер не ответил. Обновите список перед повтором.") from None
    if reply.status_code == 401 or (reply.status_code in (403, 503) and method == "GET"):
        raise HTTPException(503, _KEYS_UNAVAILABLE)
    if reply.status_code in _KEY_ERRORS:
        raise HTTPException(reply.status_code, _KEY_ERRORS[reply.status_code])
    if not reply.is_success:
        raise HTTPException(503, "Не удалось подтвердить результат. Обновите список.")
    if adapter is None:
        return None
    try:
        return adapter.validate_json(reply.content)
    except ValidationError:
        raise HTTPException(503, "Брокер вернул неожиданные данные.") from None


@router.get("/keys/catalogue")
async def broker_key_catalogue() -> list[_Provider]:
    return await _keys_call("GET", _KEYS + "/catalogue", TypeAdapter(list[_Provider]))


@router.get("/keys")
async def broker_keys() -> list[_Key]:
    return await _keys_call("GET", _KEYS, TypeAdapter(list[_Key]))


@router.post("/keys", dependencies=[Depends(require_same_origin)])
async def broker_key_create(body: _NewKey) -> _Key:
    return await _keys_call("POST", _KEYS, TypeAdapter(_Key), json=_payload(body))


@router.post("/keys/{key_id}", dependencies=[Depends(require_same_origin)])
async def broker_key_update(key_id: Annotated[int, Path(gt=0, le=2**63-1)], body: _KeyChange) -> _Key:
    if not body.model_fields_set - {"version", "confirm_clear"}:
        raise HTTPException(422, "Нет изменений.")
    return await _keys_call("PATCH", f"{_KEYS}/{key_id}", TypeAdapter(_Key), json=_payload(body))


@router.post("/keys/{key_id}/delete", dependencies=[Depends(require_same_origin)])
async def broker_key_delete(key_id: Annotated[int, Path(gt=0, le=2**63-1)], body: _Version) -> dict:
    await _keys_call("DELETE", f"{_KEYS}/{key_id}", None, params={"version": body.version})
    return {"deleted": key_id}


@router.post("/keys/{key_id}/test", dependencies=[Depends(require_same_origin)])
async def broker_key_test(key_id: Annotated[int, Path(gt=0, le=2**63-1)]) -> _Verdict:
    return await _keys_call("POST", f"{_KEYS}/{key_id}/test", TypeAdapter(_Verdict))

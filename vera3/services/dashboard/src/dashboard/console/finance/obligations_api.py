"""API экрана «Я должен» / «Мне должны» и ленты платежей (F7). Только личный контур; правки — владельца."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.events.visibility import not_hidden_sql
from vera_shared.finance import obligations, obligations_owner, plan_repo, plan_rules
from vera_shared.finance.obligations import MANUAL_SELF, ObligationDraft
from vera_shared.projects.source_identity import veranda_mail_pattern
from vera_shared.redact_cut import mask_then_cut
from vera_shared.timeutil import utc_naive_now

from dashboard.console import actions
from dashboard.console.finance import ledger, overview, scope
from dashboard.console.financier.deps import personal_event_sql

router = APIRouter(prefix="/obligations")
Ident = Annotated[int, Path(ge=1, le=2**62)]
Money = Annotated[Decimal, Field(ge=0, max_digits=30, decimal_places=8)]
MONEY_FIELDS = ("total_amount", "remaining_amount", "amount", "next_amount")
Kind = Literal["debt", "subscription", "salary", "project", "bill", "compensation", "other"]
# Ключи переноса из календаря: ручная запись их не занимает, иначе перенос принял бы её за свою.
RESERVED_ORIGINS = ("ledger:", "calendar:")
# Поля, которые владелец задаёт при создании; они же отмечаются в owner_fields (миграция 111).
CREATED_FIELDS = ("title", "terms", "kind", "total_amount", "remaining_amount", "schedule")
EXCERPT = 500
MAX_SLOTS = 120  # правило с началом в далёком прошлом не должно разворачиваться в тысячи платежей


class ObligationEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    terms: str | None = Field(default=None, max_length=2000)
    kind: Kind | None = None
    status: Literal["active", "paused", "closed"] | None = None
    total_amount: Money | None = None
    remaining_amount: Money | None = None
    schedule: dict[str, Any] | None = Field(default=None, description="once: due_on or due_earliest/due_latest; monthly: day or window=month, start, amount")


class PlanEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    due_on: date | None = None
    due_text: str | None = Field(default=None, min_length=1, max_length=120)
    due_latest: date | None = None
    amount: Money | None = None
    amount_is_estimate: bool | None = None
    status: Literal["planned", "cancelled"] | None = None

    @model_validator(mode="after")
    def one_due(self) -> PlanEdit:
        if self.due_on and (self.due_text or self.due_latest):
            raise ValueError("Укажите либо дату, либо крайний срок")
        if bool(self.due_text) != bool(self.due_latest):
            raise ValueError("Для плавающего срока нужны текст и крайняя дата")
        return self

    def changes(self) -> dict[str, Any]:
        data = self.model_dump(exclude_unset=True)
        # Срок — одно из двух (ограничение таблицы): новая дата снимает плавающий срок, и наоборот.
        if data.get("due_on"):
            data.update(due_text=None, due_latest=None)
        elif data.get("due_text"):
            data["due_on"] = None
        return data


class ObligationCreate(BaseModel):
    """Новое обязательство владельца. Контур всегда manual:self: из запроса его не задать."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    direction: Literal["i_owe", "owed_to_me"]
    kind: Kind = "debt"
    title: str = Field(min_length=1, max_length=160)
    currency: str = Field(min_length=3, max_length=8)
    total_amount: Money | None = None
    remaining_amount: Money | None = None
    terms: str | None = Field(default=None, max_length=2000)
    schedule: dict[str, Any] | None = Field(default=None, description="once: due_on or due_earliest/due_latest; monthly: day or window=month, start, amount")
    origin_ref: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9:._-]*$")
    event_ids: list[Annotated[int, Field(ge=1, le=2**62)]] = Field(default_factory=list, max_length=20)

    @field_validator("currency")
    @classmethod
    def currency_code(cls, value: str) -> str:
        value = value.upper()
        if not value.isascii() or not value.isalnum() or not value[0].isalpha():
            raise ValueError("Валюта — код из латинских букв, например USD")
        return value

    @field_validator("origin_ref")
    @classmethod
    def own_key(cls, value: str) -> str:
        if value.lower().startswith(RESERVED_ORIGINS):
            raise ValueError("Этот ключ занят переносом из календаря")
        return value

    @field_validator("terms")
    @classmethod
    def empty_terms(cls, value: str | None) -> str | None:
        return value or None

    @model_validator(mode="after")
    def remaining_fits(self) -> ObligationCreate:
        if self.remaining_amount is not None and self.total_amount is None:
            raise ValueError("Чтобы указать остаток, укажите и сумму")
        if self.remaining_amount is None:
            self.remaining_amount = self.total_amount
        elif self.remaining_amount > self.total_amount:  # type: ignore[operator]
            raise ValueError("Остаток не может быть больше суммы")
        self.event_ids = sorted(set(self.event_ids))
        return self

    def draft(self, at: str) -> ObligationDraft:
        marks: dict[str, Any] = {name: {"at": at} for name in CREATED_FIELDS if getattr(self, name) is not None}
        if self.remaining_amount is not None:
            # Как правка владельца: остаток считается от его значения, оплаты до создания в нём уже учтены.
            marks["remaining_amount"].update(value=str(self.remaining_amount), paid="0")
        return ObligationDraft(
            direction=self.direction, kind=self.kind, title=self.title, currency=self.currency,
            scope_ref=MANUAL_SELF, source="owner", total_amount=self.total_amount,
            remaining_amount=self.remaining_amount, terms=self.terms, schedule=self.schedule,
            origin_ref=self.origin_ref, owner_fields=marks)


_HAS_OWNER_FIELDS = (
    "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema()"
    " AND table_name = 'fin_obligations' AND column_name = 'owner_fields')")
_STORED = (
    "SELECT o.direction, o.kind, o.title, o.currency, o.total_amount, o.remaining_amount, o.terms, o.schedule,"
    " o.source, o.scope_ref, o.owner_fields -> 'remaining_amount' ->> 'value' AS owner_remaining,"
    " ARRAY(SELECT x.event_id FROM fin_obligation_sources x WHERE x.obligation_id = o.id ORDER BY 1) AS events"
    " FROM fin_obligations o WHERE o.id = :id")


def _json(value: Any) -> Any:
    if isinstance(value, str):
        value = json.loads(value)
    return None if value is None else json.loads(json.dumps(value, default=str))


def _same_money(stored: Any, wanted: Decimal | None) -> bool:
    return (stored is None and wanted is None) or (
        stored is not None and wanted is not None and Decimal(str(stored)) == wanted)


async def _same_record(s: Any, ident: int, new: ObligationCreate) -> bool:
    """Повтор того же запроса — та же запись владельца в его контуре с теми же данными и основаниями."""
    row = (await s.execute(text(_STORED), {"id": ident})).first()
    if row is None or row.scope_ref != MANUAL_SELF or row.source != "owner":
        return False
    remaining = row.owner_remaining if row.owner_remaining is not None else row.remaining_amount
    return ((row.direction, row.kind, row.title, row.currency, row.terms)
            == (new.direction, new.kind, new.title, new.currency, new.terms)
            and _same_money(row.total_amount, new.total_amount) and _same_money(remaining, new.remaining_amount)
            and _json(row.schedule) == _json(new.schedule) and list(row.events) == new.event_ids)


async def _personal_events(s: Any, ids: list[int]) -> list[tuple[int, str]]:
    """Только существующие, не скрытые и личные события (как у Финансиста: не почта и не SePay Веранды)."""
    if not ids:
        return []
    stmt = text(
        f"SELECT e.id, e.content_text FROM events e WHERE e.id IN :ids AND {not_hidden_sql('e')}"
        f" AND {personal_event_sql(s)} AND e.project = 'personal' ORDER BY e.id"
    ).bindparams(bindparam("ids", expanding=True))
    rows = await s.execute(stmt, {"ids": ids, "veranda_mail_pattern": veranda_mail_pattern()})
    return [(r.id, mask_then_cut(r.content_text, EXCERPT)) for r in rows]


def _out(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    for name in MONEY_FIELDS:
        if isinstance(data.get(name), Decimal):
            data[name] = format(data[name].normalize(), "f")
    if isinstance(data.get("schedule"), str):
        data["schedule"] = json.loads(data["schedule"])
    return data


@router.get("")
async def get_obligations(direction: Literal["i_owe", "owed_to_me"]) -> dict:
    rows = await obligations.list_obligations(await scope.confirmed_refs(), direction)
    return {"direction": direction, "items": [_out(r) for r in rows]}


@router.get("/feed")
async def get_feed(days: Annotated[int, Query(ge=1, le=366)] = 90) -> dict:
    today = ledger.today()
    rows = await obligations.plan_feed(await scope.confirmed_refs(), today - timedelta(days=366), today + timedelta(days=days))
    return {"today": today.isoformat(), "items": [_out(r) for r in rows]}


async def _check_schedule_account(schedule: dict | None, currency: str) -> None:
    """An optional plan account must be a real personal account in the same currency."""
    if not schedule or "account_id" not in schedule:
        return
    ident = schedule["account_id"]
    if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{64}", ident):
        raise HTTPException(422, "Выберите существующий личный счёт")
    accounts = (await overview.read(limit=1))["account_options"]
    if not any(a["id"] == ident and a["currency"] == currency and a.get("owner", "self") == "self" for a in accounts):
        raise HTTPException(422, "Выберите личный счёт в валюте обязательства")


@router.post("", status_code=201, dependencies=[Depends(actions.require_same_origin)])
async def create_obligation(new: ObligationCreate, response: Response) -> dict:
    """Завести обязательство владельца одной транзакцией: запись, основания и план.

    Проводки, доход, оплаты и правила F5 не создаются: прошлые оплаты видны только через остаток.
    Повтор с тем же origin_ref и теми же данными — та же запись (200), с другими — 409.
    """
    today = ledger.today()
    if new.kind == "debt" and new.remaining_amount is None and (new.schedule or {}).get("period") == "monthly":
        # План долга останавливает только остаток (без него он равен сумме): иначе долг стал бы бесконечным.
        raise HTTPException(422, "Для долга с платежом каждый месяц укажите всю сумму")
    if new.schedule is not None:
        try:
            slots = plan_rules.desired(new.schedule, new.remaining_amount, today)
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            raise HTTPException(422, "Не получилось разобрать правило платежей") from exc
        if len(slots) > MAX_SLOTS:
            raise HTTPException(422, "Слишком много платежей в плане: проверьте месяц начала")
    await _check_schedule_account(new.schedule, new.currency)
    draft = new.draft(utc_naive_now().isoformat())
    refs = await scope.confirmed_refs()
    async with get_session() as s:
        if not await s.scalar(text(_HAS_OWNER_FIELDS)):
            raise HTTPException(503, "Добавление обязательств будет доступно после обновления хранилища")
        result = await obligations.upsert_obligation(draft, refs, session=s)
        if result is None:
            raise HTTPException(403, "Запись вне личного контура")
        ident, created = result
        if not created:
            if not await _same_record(s, ident, new):
                raise HTTPException(409, "Запись с этим ключом уже есть, и данные в ней другие")
            response.status_code = 200
            return {"ok": True, "id": ident, "created": False}
        events = await _personal_events(s, new.event_ids)
        if [event_id for event_id, _ in events] != new.event_ids:
            # Исключение откатывает всю транзакцию: обязательство не остаётся без своих оснований.
            raise HTTPException(422, "Событие не отмечено личным или недоступно. Основание можно написать в условиях.")
        for event_id, excerpt in events:
            await obligations.add_source(ident, event_id, excerpt, session=s)
        await plan_repo.rebuild_plan(ident, today, session=s)
    return {"ok": True, "id": ident, "created": True}


@router.post("/{obligation_id}/edit", dependencies=[Depends(actions.require_same_origin)])
async def edit_obligation(obligation_id: Ident, change: ObligationEdit) -> dict:
    changes = change.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(422, "Нечего менять")
    refs = await scope.confirmed_refs()
    if isinstance(change.schedule, dict) and "account_id" in change.schedule:
        rows = [row for direction in ("i_owe", "owed_to_me")
                for row in await obligations.list_obligations(refs, direction)]
        current = next((row for row in rows if row["id"] == obligation_id), None)
        if current is None:
            raise HTTPException(404, "Обязательство не найдено")
        await _check_schedule_account(change.schedule, current["currency"])
    try:
        found = await obligations_owner.edit_obligation(obligation_id, changes, refs,
                                                        ledger.today())
    except obligations_owner.ObligationEditsUnavailable as exc:
        raise HTTPException(503, "Правка обязательств будет доступна после обновления хранилища") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(422, "Правка не принята: проверьте правило платежей") from exc
    if not found:
        raise HTTPException(404, "Обязательство не найдено")
    return {"ok": True}


@router.post("/plan/{item_id}/edit", dependencies=[Depends(actions.require_same_origin)])
async def edit_plan_item(item_id: Ident, change: PlanEdit) -> dict:
    changes = change.changes()
    if not changes:
        raise HTTPException(422, "Нечего менять")
    if not await obligations.edit_plan_item(item_id, changes, await scope.confirmed_refs()):
        raise HTTPException(404, "Платёж не найден")
    return {"ok": True}

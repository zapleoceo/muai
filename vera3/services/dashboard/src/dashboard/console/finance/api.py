"""Личный финансовый журнал. Операции записи меняют только документы владельца."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request

from dashboard.console import actions, session, studio_broker
from dashboard.console.finance import (
    account_selection,
    accounts_api,
    balance_forecast,
    balances,
    budget_agent,
    bybit_ledger,
    bybit_pay,
    bybit_setup,
    bybit_sync,
    calendar_api,
    calendar_month,
    feed_api,
    fx_api,
    history,
    ledger,
    letter_decisions,
    letter_read,
    mono_api,
    obligations_api,
    overview,
    pairs_api,
    poster_overview,
    poster_review,
    queue_api,
    same_purchase,
)
from dashboard.console.financier import api as financier_api
from dashboard.console.studio_team import finance_read as fr
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/console/api/finance", dependencies=[Depends(session.require_console)])
router.include_router(mono_api.router)
router.include_router(calendar_api.router)
router.include_router(calendar_month.router)
router.include_router(balance_forecast.router)
router.include_router(fx_api.router)
router.include_router(feed_api.router)
router.include_router(queue_api.router)
router.include_router(pairs_api.router)
router.include_router(accounts_api.router)
router.include_router(obligations_api.router)
router.include_router(financier_api.router)
Month = Annotated[str, Query(pattern=r"^(?:[0-9]{4}-[0-9]{2})?$")]
Key = Annotated[str, Path(pattern=r"^(?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|bybit-[0-9a-f]{32}|pay-[0-9a-f]{64}|evt-[1-9][0-9]{0,17}-[0-9]{1,9})$")]


@router.get("")
async def get_dashboard(month: Month = "") -> dict:
    book = await fr.rows(ledger.STORE)
    return ledger.dashboard(book, month, same_purchase.uncounted(book, await same_purchase.known(book)))


@router.get("/overview", dependencies=[Depends(bybit_setup.settings)])
async def get_overview(before_day: str = Query("", pattern=r"^(?:[0-9]{4}-[0-9]{2}-[0-9]{2})?$"),
                       before_id: str = Query("", max_length=128)) -> dict:
    return await overview.read(before_day, before_id, named=True)


@router.get("/balances")
async def get_balances(month: Month = "") -> dict:
    return await balances.read(month)


@router.post("/balances/color", dependencies=[Depends(actions.require_same_origin)])
async def color_account(change: balances.Color) -> dict:
    return await balances.save(change)


@router.post("/balances/shown", dependencies=[Depends(actions.require_same_origin)])
async def show_account(change: balances.Shown) -> dict:
    return await balances.save(change)


@router.post("/balances/selection", dependencies=[Depends(actions.require_same_origin)])
async def select_accounts(change: balances.Selection) -> dict:
    return await balances.save(change, account_selection.exclusions)


@router.post("/balances/snapshot", dependencies=[Depends(actions.require_same_origin)])
async def save_balance(change: balances.Snapshot) -> dict:
    return await balances.save(change)


@router.post("/bybit/prepare", dependencies=[Depends(actions.require_same_origin)])
async def prepare_bybit() -> dict:
    return await bybit_setup.prepare()


@router.post("/bybit/connect", dependencies=[Depends(actions.require_same_origin)])
async def connect_bybit(request: Request) -> dict:
    result = await bybit_setup.connect(request)
    if wake := getattr(request.app.state, "bybit_wake", None):
        wake.set()
    return result


@router.get("/bybit/status", dependencies=[Depends(bybit_setup.settings)])
async def bybit_status() -> dict:
    return await bybit_sync.status()


@router.get("/bybit/history", dependencies=[Depends(bybit_setup.settings)])
async def bybit_history() -> dict:
    return {"endpoints": await bybit_ledger.completeness()}


@router.get("/poster/review/{ident}")
async def get_poster_review(ident: Annotated[str, Path(max_length=64)]) -> dict:
    """Одна операция кафе для решения, чья она: сумма со знаком, состояние и отпечаток seen."""
    return await poster_overview.one(ident)


@router.post("/poster/review", dependencies=[Depends(actions.require_same_origin)])
async def review_poster(change: poster_review.Decision) -> dict:
    """Владелец или его агент решает, чья это операция кафе. В Poster ничего не меняется."""
    return await poster_overview.decide(change)


@router.post("/bybit/sync", dependencies=[Depends(actions.require_same_origin), Depends(bybit_setup.settings)])
async def sync_bybit(month: str = Body(embed=True, pattern=r"^[0-9]{4}-[0-9]{2}$")) -> dict:
    return await bybit_sync.sync(month)


@router.get("/suggestions", dependencies=[Depends(bybit_setup.settings)])
async def suggestions(month: Month = "", before: str = Query("", pattern=r"^[0-9]{0,18}$")) -> dict:
    return await (budget_agent.collect(month, before) if before else bybit_sync.review(month))


@router.get("/evidence/{key}", dependencies=[Depends(bybit_setup.settings)])
async def evidence(key: Key) -> dict:
    item = await bybit_sync.proposal(key)
    if not item:
        raise HTTPException(404, "Источник больше недоступен")
    return {k: item[k] for k in ("source", "preview", "excerpt")}


@router.get("/history", dependencies=[Depends(bybit_setup.settings)])
async def review_month(month: Month) -> dict:
    return await history.history_preview(month)


@router.post("/history/apply", dependencies=[Depends(actions.require_same_origin), Depends(bybit_setup.settings)])
async def classify_history(choice: history.HistoryChoice) -> dict:
    return await history.apply_history(choice)


@router.post("/history/forget/{key}", dependencies=[Depends(actions.require_same_origin), Depends(bybit_setup.settings)])
async def drop_rule(key: Key, month: Month, rev: int = Body(embed=True, ge=1)) -> dict:
    return await history.forget_rule(month, rev, key)


@router.post("/history/undo", dependencies=[Depends(actions.require_same_origin), Depends(bybit_setup.settings)])
async def restore_history(month: Month, rev: int = Body(embed=True, ge=1)) -> dict:
    return await history.undo_history(month, rev)


@router.get("/broker")
async def broker(month: Month = "") -> dict:
    start, end = ledger.period(month)
    end = min(end, datetime.now(UTC).date() + timedelta(days=1))
    if start >= end:
        return {"available": False, "reason": "Месяц ещё не начался по UTC"}
    try:
        data = await studio_broker.usage(start=start, end=end)
    except HTTPException:
        return {"available": False, "reason": "Расходы Брокера сейчас недоступны"}
    total = data.get("total", {})
    if total.get("cost_usd") is None:
        return {"available": False, "reason": "Брокер не вернул сумму"}
    return {"available": True, "usd": str(total["cost_usd"]), "calls": total.get("calls"),
            "start": start, "through": end - timedelta(days=1)}


async def _validate_candidate(record: ledger.Record, candidate: dict, rows: list[dict], posted: set[str]) -> None:
    if candidate["proof"] and candidate["proof"] in posted:
        raise HTTPException(409, "Эта операция уже обработана. Обновите очередь")
    if record.archived:
        return
    if candidate.get("source") == bybit_pay.CHANNEL:
        # Funding evidence proves a debit, not a final Pay order. Only explicit
        # owner review may make a separate journal record, with source facts intact.
        if (record.day.isoformat() != candidate["day"] or record.currency != candidate["currency"]
                or record.amount != Decimal(candidate["amount"]) or record.kind not in ("expense", "transfer")
                or not {"payer", "account_owner"}.issubset(record.model_fields_set)
                or record.payer != "self" or record.account_owner != "self" or not record.account):
            raise HTTPException(422, "Сверьте успешный Bybit Pay и подтвердите собственный счёт, дату и сумму списания")
    if await same_purchase.for_evidence(rows, [candidate]):
        raise HTTPException(409, "Платёж уже учтён. Уведомление добавлено к его доказательствам")
    if candidate["classification"] in ("declined", "hold"):
        raise HTTPException(422, "Подтверждения нет. Можно только отклонить предложение")
    if not record.separate and letter_decisions.signature(candidate) in letter_decisions.known_signatures(rows):
        raise HTTPException(409, "Уже есть запись с этой суммой. Подтвердите отдельную операцию")


@router.post("/{key}", dependencies=[Depends(actions.require_same_origin), Depends(bybit_setup.settings)])
async def save(key: Key, record: ledger.Record) -> dict:
    async with st.atomic():
        old = await st.find(ledger.STORE, key)
        if (old["rev"] if old else 0) != record.rev:
            raise HTTPException(409, "Запись изменилась. Обновите страницу")
        original = old or {}
        proposal = key.startswith(("evt-", "bybit-", bybit_pay.KEY))
        if proposal and (not old or old.get("reopened")):
            candidate = await bybit_sync.proposal(key)
            if not candidate:
                raise HTTPException(404, "Предложение недоступно. Обновите список")
            rows = await st.rows(ledger.STORE)
            await _validate_candidate(record, candidate, rows, await letter_read.posted_proofs(rows))
            original = candidate
        if record.kind in ("opening", "budget"):
            ledger.validate_unique(record, key, await st.rows(ledger.STORE))
        body = {**record.clean(), "source": original.get("source", "Вручную"),
                "proof": original.get("proof", ""), "classification": original.get("classification"),
                "account_key": original.get("account_key", ""),
                **{who: original.get(who, "unknown") for who in ("payer", "account_owner") if proposal and who not in record.model_fields_set}}
        body.update({k: value for k in ("bank_code", "card", "target_key", "merchant_ref", "merchant_side")
                     if (value := getattr(record, k, "") or original.get(k))})
        if old and not old.get("reopened"):
            if (old.get("by") == "bank" or old.get("owner_inferred")) and not old.get("owner_answer") and all(
                    old.get(k) == body.get(k) for k in ("payer", "account_owner")):
                body["owner_inferred"] = True
            for field in ("purpose", "rule_exception", "applied_rule", "verified_recipient", "provisional", "auto_since"):
                if field in old:
                    body[field] = old[field]
        else:
            await ledger.provisional(body)
        if record.remove_link:
            body.pop("verified_recipient", None)
        elif record.recipient_code and not record.archived:
            candidate = await letter_read.proposal(key) if key.startswith("evt-") else None
            if not candidate:
                raise HTTPException(422, "Нужен доступный первоисточник")
            body["verified_recipient"] = letter_decisions.bind_recipient(candidate, record.recipient_code)
        if not record.archived and key.startswith("evt-") and (not old or old.get("reopened")):
            state = await st.find(history.STORE, history.KEY) or {}
            rule = letter_decisions.rule_for(original, body, state)
            if rule and not record.separate and body["kind"] == original["kind"] and body["category"] in ("", rule["category"]):
                body.update(category=rule["category"], purpose=rule["name"], applied_rule=rule["name"])
        if old and (old.get("category") != body["category"] or record.remove_link or record.recipient_code):
            body.pop("applied_rule", None)
        if body["classification"] in ("declined", "hold") and not record.archived:
            raise HTTPException(422, "Удержания и отказы нельзя провести в журнале")
        if old and not old.get("reopened"):
            await st.put("finance_undo", key, old)
        elif proposal:
            await st.put("finance_undo", key, {"reopened": True, "archived": True})
        body["can_undo"] = bool(old or proposal)
        return await st.edit(ledger.STORE, key, record.rev, body)


@router.post("/{key}/undo", dependencies=[Depends(actions.require_same_origin)])
async def undo(key: Key, rev: int = Body(embed=True, ge=1)) -> dict:
    async with st.atomic():
        current = await st.require(ledger.STORE, key)
        if current["rev"] != rev or not current.get("can_undo"):
            raise HTTPException(409, "Запись уже изменилась. Обновите страницу")
        previous = await st.require("finance_undo", key)
        if previous.get("kind") in ("opening", "budget"):
            fields = {k: v for k, v in previous.items() if k in ledger.Record.model_fields}
            ledger.validate_unique(ledger.Record(**fields), key, await st.rows(ledger.STORE))
        return await st.edit(ledger.STORE, key, rev, {**previous, "can_undo": False})

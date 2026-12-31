"""История Poster для обзора Финансов: покрытие, сверка депозита и решение владельца."""
from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from vera_shared.finance import deposit_repo, repo
from vera_shared.finance.deposit_repo import (
    CHARGED,
    DIVIDEND,
    MISSING,
    OP_TYPE,
    ORDER,
    TOPUP,
)

from dashboard.console.finance import (
    balances,
    ledger,
    poster,
    poster_coverage,
    poster_names,
    poster_owner,
    poster_review,
    poster_rows,
    poster_status,
)
from dashboard.console.studio_team import state as st


async def _points(through: str = "9999") -> list[poster_owner.Point]:
    """Прочитанные остатки депозита по времени чтения."""
    saved = await st.find(balances.STORE, poster.CURRENCY) or {}
    return sorted((datetime.fromisoformat(p["observed_at"]), Decimal(p["balance"])) for p in saved.get("snapshots", [])
                  if p["account"] == poster_names.ACCOUNT and p.get("provider") == poster_names.SOURCE and p["day"] <= through)


async def _reconciled(rows: list[dict], doc: dict, owners: dict, state: dict[str, dict], through: str) -> str:
    """Остаток на начало и конец одного срока против операций за этот же срок. Чего-то не знаем — не сверяем."""
    points = await _points(through)
    if len(points) < 2:
        return " Сверка депозита: неизвестно, нужен остаток хотя бы за два дня."
    (start, opening), (end, closing) = points[0], points[-1]
    inside = [(r, owners[r["id"]].mine) for r in rows if r["op"] in (OP_TYPE, TOPUP) and start < r["at"] <= end]
    read = {name: state.get(name) for name in (poster.CLIENT, poster_names.CHECKS, poster.CASHFLOW)}
    gaps = [text for text, missing in (
        ("не весь срок прочитан по чекам и пополнениям",
         not poster_coverage.verified(doc, poster.coverage_stream())(start, end)),
        ("остаток давно не читался", not poster_status.fresh(read[poster.CLIENT])),
        ("чеки не прочитаны до конца срока", not poster_status.covers(read[poster_names.CHECKS], end) or not poster_status.has(rows, OP_TYPE, ORDER)),
        ("пополнения не читаются", not poster.reads(TOPUP)),
        ("пополнения не прочитаны до конца срока", poster.reads(TOPUP) and (
            not poster_status.covers(read[poster.CASHFLOW], end) or poster_status.read_status(read[poster.CASHFLOW], rows, TOPUP) != "прочитано")),
        ("есть неразобранные чеки", any(p["to"] >= f"{start.astimezone(st.TZ):%Y-%m-%d}" for p in doc.get("pending", {}).values())),
        ("есть неподтверждённые пополнения", any(r["state"] == CHARGED and mine is None for r, mine in inside)),
        ("Poster перестал показывать часть операций", any(r["state"] == MISSING and mine is not False for r, mine in inside)),
    ) if missing]
    term = f" Сверка депозита с {start.astimezone(st.TZ):%d.%m.%Y %H:%M} по {end.astimezone(st.TZ):%d.%m.%Y %H:%M}"
    if gaps:
        return f"{term}: неизвестно, {', '.join(gaps)}."
    total = {op: sum(Decimal(str(r["amount"])) for r, mine in inside if r["op"] == op and r["state"] == CHARGED and mine)
             for op in (TOPUP, OP_TYPE)}
    gap = closing - opening - total[TOPUP] - total[OP_TYPE]
    return (f"{term}: было {opening:f}, пополнения {total[TOPUP]:f}, списания {-total[OP_TYPE]:f}, стало {closing:f} "
            f"{poster.CURRENCY}" + (f"; не объяснено {gap:f}." if gap else "; сходится."))


async def _shown(scope: str, row: dict) -> dict:
    doc = await poster_review.load(scope)
    rows = await deposit_repo.entries(poster_names.SOURCE + ":" + scope)
    owners = poster_owner.owners([*(r for r in rows if r["id"] != row["id"]), row], doc.get("decisions", {}), await _points(),
                                covered=None if doc.get("pending") or doc.get("unclear") else
                                poster_coverage.verified(doc, poster.coverage_stream()))
    shown = poster_rows.item({**row, "cash_since": await ledger.active_day()}, owners[row["id"]])
    return {**shown, "signed_amount": format(Decimal(str(row["amount"])), "f"),
            "source_state": row["state"], "seen": poster_review.token(row, doc), "decision": poster_review.answer(row, doc)}


async def one(ident: str) -> dict:
    """Одна операция кафе по её id: сумма со знаком источника, состояние, отпечаток и действующее решение."""
    scope = poster.account_scope()
    return await _shown(scope, await poster_review.find_row(scope, ident))


async def decide(change: poster_review.Decision) -> dict:
    scope = poster.account_scope()
    return await _shown(scope, await poster_review.decide(scope, change))


async def overview(through: str) -> tuple[list[dict], list[dict], dict]:
    """История, строка подключения и покрытие источника для обзора Финансов."""
    if not poster.configured():
        return [], [], {"source": poster_names.ACCOUNT, "status": "Чтение выключено: ключ, аккаунт и клиент Poster не подтверждены."}
    scope = poster.account_scope()
    state = {r["endpoint"]: r for r in await repo.scope_report(poster_names.SOURCE, scope)}
    contact = (state.get(poster.CLIENT) or {}).get("last_ok_at")
    doc = await poster_review.load(scope)
    history, flow = await deposit_repo.entries(poster_names.SOURCE + ":" + scope), state.get(poster.CASHFLOW)
    owners = poster_owner.owners(history, doc.get("decisions", {}), await _points(),
                                covered=None if doc.get("pending") or doc.get("unclear") else
                                poster_coverage.verified(doc, poster.coverage_stream()))
    rows = [r for r in history if str(r["day"]) <= through]
    connection = {"account": poster_names.ACCOUNT, "currency": poster.CURRENCY, "connection": "Poster",
                  "contact": contact.replace(tzinfo=UTC).isoformat() if contact else None}
    coverage = {"source": poster_names.ACCOUNT, "status": (
        f"Остаток: {poster_status.read_status(state.get(poster.CLIENT))}. "
        f"Списания по чекам и заказы: {poster_status.read_status(state.get(poster_names.CHECKS), rows, OP_TYPE, ORDER)}. "
        f"Пополнения: {poster_status.flow_status(TOPUP, flow, rows, owners)}. "
        f"Дивиденды: {poster_status.flow_status(DIVIDEND, flow, rows, owners)}. "
        "Оплата с депозита входит в расходы. Пополнение из своих денег — перевод; подтверждённое внешнее возмещение — возврат расходов на депозит. "
        "Заказ, оплаченный наличными, — расход со счёта «Наличные». Остальные заказы и дивиденды показаны справочно."
        + await _reconciled(rows, doc, owners, state, through))}
    active = await ledger.active_day()
    return [poster_rows.item({**r, "cash_since": active}, owners[r["id"]]) for r in rows], [connection], coverage

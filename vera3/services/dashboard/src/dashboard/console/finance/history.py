"""Owner-initiated review of a month. Neither preview nor a saved rule can post money."""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.redact_view import redact_view

from dashboard.console.finance import bidv, bybit, bybit_sync, ledger, mono_api, sources
from dashboard.console.inbox import repo
from dashboard.console.studio_team import finance_read as fr
from dashboard.console.studio_team import state as st

STORE = "finance_review"
KEY = "groups"
TYPES = ("income", "expense", "transfer", "refund")


class HistoryChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    month: str = Field(pattern=r"^\d{4}-\d{2}$")
    rev: int = Field(ge=0)
    selection: dict[str, str] = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=80)
    category: str = Field(min_length=1, max_length=80)
    action: Literal["classify", "join", "split", "except"] = "classify"
    remember: bool = False
    confirm_payments: bool = False


def _stamp(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


async def _state() -> dict:
    return await st.find(STORE, KEY) or {"links": {}, "rules": {}, "rev": 0}


def _hint(name: str, kind: str) -> str:
    if kind == "income":
        return "Поступления"
    if kind == "transfer":
        return "Свои счета"
    for term, category in (("аптек", "Здоровье"), ("pharmacy", "Здоровье"), ("такси", "Транспорт"),
                           ("кафе", "Кафе"), ("кофе", "Кафе"), ("книг", "Книги"), ("маркет", "Покупки")):
        if term in name.casefold():
            return category
    return ""


def _classify(entry: dict, candidate: dict, state: dict, duplicate: bool) -> dict:
    """A missing merchant or different payment party cannot silently inherit a rule."""
    kind = entry["kind"]
    role = (kind, entry.get("payer", "unknown"), entry.get("account_owner", "unknown"))
    profile = candidate["merchant"]
    key = sources.group_key(candidate, entry)
    group = state["links"].get(key, key) if key else ""
    rule = state["rules"].get(group)
    posted = bool(entry.get("rev")) and not entry.get("reopened")
    reason = ""
    if kind not in TYPES or candidate["classification"] in ("bill", "hold", "declined", "unverified", "offer"):
        reason = candidate["reason"]
    elif role[1:] != ("self", "self"):
        reason = "Требуется сверка плательщика и владельца счёта"
    elif not posted and entry["day"] > ledger.today().isoformat():
        reason = "Дата ещё не наступила"
    elif not posted and (duplicate or kind == "transfer"):
        reason = "Сверьте возможный повтор или счета перевода"
    elif not key:
        reason = "Получатель не установлен или виден только посредник"
    elif profile["mixed"] or entry.get("rule_exception"):
        reason = "Смешанный продавец или отдельное исключение"
    elif rule and any(c and c != rule["category"] for c in (profile["category"], entry.get("category"))):
        reason = "Категория чека или записи отличается от правила"
    name = (entry.get("purpose") or (rule or {}).get("name") or profile["name"] or entry["title"])[:80]
    category = profile["category"] or entry.get("category") or (rule or {}).get("category") or _hint(name, kind)
    ident = entry["id"]
    return {"id": ident, "kind": kind, "posted": posted, "day": entry["day"], "currency": entry["currency"],
            "amount": format(Decimal(entry["amount"]), "f"), "name": name, "category": category, "source": entry["source"],
            "payer": role[1], "account_owner": role[2], "reason": reason, "rule": rule, "key": key,
            "confirmation_required": candidate.get("needs_review", True) and not posted or posted and "unknown" in role[1:],
            "group": group if not reason else ident, "alias": bool(key and group != key),
            "receipt_category": profile["category"], "confirmed": posted or bool(candidate.get("confirmed")),
            "stamp": _stamp(ident, entry["rev"], role, key, profile, candidate["proof"], entry["day"],
                            entry["currency"], entry["amount"], reason)}


def _enabled() -> bool:
    return sources.enabled() or bool(bybit.account_scope())


async def _card_candidates(month: str, existing: dict) -> dict:
    """Use only cached records of the active account, including corrections across months."""
    scope = bybit.account_scope()
    if not scope:
        return {}
    periods = {month} | {key[6:10] + "-" + key[10:12] for key, entry in existing.items()
                         if key.startswith("bybit-") and not entry["archived"] and entry["day"].startswith(month)}
    items = {}
    for period in sorted(periods):
        doc = await st.find(bybit_sync.STORE, f"{scope}/{period}") or {}
        for key, item in doc.get("items", {}).items():
            row = existing.get(key, item)
            if not row.get("archived") and row["day"].startswith(month):
                items[key] = {**item, "rev": 0}
    answered = await bybit_sync.confirmed(items.values())
    return {key: {**item, **answered.get(key, {})} for key, item in items.items()}


async def _month(month: str, state: dict, rows=st.rows) -> tuple[list[dict], dict]:
    start, end = ledger.period(month)
    if not _enabled():
        return [], {}
    month = start.strftime("%Y-%m")
    book = await rows(ledger.STORE)
    existing = {r["id"]: r for r in book if not r.get("reopened")}
    confirmed = {r["proof"] for r in existing.values() if r.get("proof")}
    known = sources.known_signatures(book)
    left, right = (datetime.combine(d, time(), st.TZ).astimezone(UTC).replace(tzinfo=None) for d in (start, end))
    ids = {int(r["id"].split("-")[1]) for r in existing.values()
           if r["id"].startswith("evt-") and not r["archived"] and r["day"].startswith(month)}
    stmt = sources.query().where(or_(sources.received(left, right), E.id.in_(ids)))
    chats, own = await repo.work_chats(), bidv.owned(book)
    candidates = {}
    saved = sources.saved_ids(list(existing.values()))
    async with get_session() as db:
        result = await db.stream(stmt.order_by(E.occurred_at.desc(), E.id.desc()).execution_options(yield_per=200))
        async for row in result.mappings():
            for item in sources.extract(dict(row), chats, own, saved=saved):
                item.pop("excerpt")
                stored = existing.get(item["id"])
                if stored:
                    if stored["archived"] or not stored["day"].startswith(month):
                        continue
                elif item["proof"] in confirmed or not item["day"].startswith(month):
                    continue
                identity = item["id"] if stored else item["proof"] or item["id"]
                if identity in candidates:
                    sources.merge_evidence(candidates[identity], item)
                else:
                    candidates[identity] = item
    stored = [item for item in candidates.values() if item["id"] in existing]
    fresh = sources.fold_invoices([item for item in candidates.values() if item["id"] not in existing], stored)
    candidates = {item["id"]: item for item in (*fresh, *stored)}
    candidates.update(await _card_candidates(month, existing))
    counts, twins = defaultdict(int), Counter(item.get("twin") for item in candidates.values() if sources.moved(item))
    for item in candidates.values():
        if item["id"] not in existing and sources.moved(item):
            counts[sources.signature(item)] += 1
    report, originals = [], {}
    for item in candidates.values():
        key = item["id"]
        saved = existing.get(key)
        sig = sources.signature(item)
        report.append(_classify(saved or item, item, state, sig in known or counts[sig] > 1
                                or bool(item.get("twin")) and twins[item["twin"]] > 1))
        originals[key] = item
    categories = defaultdict(set)
    for row in report:
        if row["receipt_category"]:
            categories[row["group"]].add(row["receipt_category"])
    for row in report:
        if len(categories[row["group"]]) > 1:
            row.update(group=row["id"], reason="Разные категории чеков. Сверьте записи отдельно")
    return report, originals


async def history_preview(month: str) -> dict:
    state = await _state()
    rows, _ = await _month(month, state, fr.rows)
    bank = await mono_api.mono_month(month)
    archive = []
    for profile in bank["profiles"]:
        for account in profile["accounts"]:
            for tx in account["items"]:
                archive.append({"day": tx["day"], "at": tx["at"], "amount": tx["amount"],
                                "account": account["account"], "currency": account["currency"],
                                "status": "hold" if tx["hold"] else "transfer_hint" if tx["transfer"] else "bank"})
    archive.sort(key=lambda tx: (tx["at"], tx["account"], tx["amount"]), reverse=True)
    return {"month": bank["month"], "rev": state["rev"], "items": rows, "enabled": _enabled(),
            "archive": archive, "extracts": bank["extracts"],
            "can_undo": bool(state.get("undo") and state["undo"]["month"] == month and _enabled())}


def _validate(choice: HistoryChoice, rows: list[dict]) -> None:
    if len(rows) != len(choice.selection) or any(r["stamp"] != choice.selection[r["id"]] for r in rows):
        raise HTTPException(409, "История изменилась. Повторите просмотр")
    if len({r["kind"] for r in rows}) != 1 or len({(r["payer"], r["account_owner"]) for r in rows}) != 1:
        raise HTTPException(422, "Выберите один вид операции и одного плательщика")
    if any(not r["posted"] for r in rows) and not choice.confirm_payments:
        raise HTTPException(422, "Сначала подтвердите фактическое движение денег")
    if choice.action == "except":
        if len(rows) != 1 or not rows[0]["posted"] or choice.remember:
            raise HTTPException(422, "Исправить отдельно можно одну запись журнала")
        return
    if any(r["reason"] for r in rows):
        raise HTTPException(422, "Сначала разберите исключения по одному")
    if any(r["receipt_category"] and r["receipt_category"] != choice.category for r in rows):
        raise HTTPException(422, "У чека своя категория. Исправьте его отдельно")
    if choice.action == "classify" and len({r["group"] for r in rows}) != 1:
        raise HTTPException(422, "Сначала подтвердите, что это один получатель")
    if choice.action == "join" and len({r["key"] for r in rows}) < 2:
        raise HTTPException(422, "Выберите разные псевдонимы одного получателя")
    if choice.action == "split" and (len({r["key"] for r in rows}) != 1 or not all(r["alias"] for r in rows)):
        raise HTTPException(422, "Выберите один объединённый псевдоним")


def _rules(choice: HistoryChoice, rows: list[dict], state: dict, label: dict) -> dict:
    links, rules = dict(state["links"]), dict(state["rules"])
    group = rows[0]["group"]
    if choice.action == "join":
        groups = {r["group"] for r in rows}
        group = _stamp("aliases", sorted(groups))
        if len({rules[k]["category"] for k in groups if k in rules}) > 1:
            raise HTTPException(409, "Категории правил различаются. Сначала отмените противоречащее правило")
        if any(k in rules for k in groups) and not choice.remember:
            raise HTTPException(409, "Есть правило. Подтвердите его для объединённой группы или сначала отмените")
        for k in groups:
            rules.pop(k, None)
        for key in {r["key"] for r in rows} | {k for k, v in links.items() if v in groups}:
            links[key] = group
    elif choice.action == "split":
        group = rows[0]["key"]
        links.pop(group, None)
    if choice.remember:
        rules[group] = label
    return {"links": links, "rules": rules}


async def apply_history(choice: HistoryChoice) -> dict:
    """Rebuild the preview under the same version fence as individual confirmations."""
    async with st.atomic():
        state = await _state()
        if choice.rev != state["rev"]:
            raise HTTPException(409, "Группа уже изменилась. Повторите просмотр")
        report, originals = await _month(choice.month, state)
        rows = [r for r in report if r["id"] in choice.selection]
        _validate(choice, rows)
        label = {"name": redact_view(choice.name), "category": redact_view(choice.category)}
        updated = _rules(choice, rows, state, label)
        backup = {}
        for row in rows:
            key = row["id"]
            previous = await st.find(ledger.STORE, key)
            rev = previous["rev"] if previous else 0
            if row["posted"]:
                body = dict(previous)
            else:
                item = originals[key]
                record = ledger.Record(rev=rev, kind=row["kind"], amount=row["amount"], currency=row["currency"],
                                       day=row["day"], title=label["name"], payer=row["payer"],
                                       account_owner=row["account_owner"])
                body = {**record.clean(), "source": row["source"], "proof": item["proof"],
                        "classification": item["classification"], "account_key": item.get("account_key", "")}
            body.pop("applied_rule", None)
            body.update(title=label["name"], category=label["category"], purpose=label["name"],
                        rule_exception=choice.action == "except", can_undo=False)
            backup[key] = previous or {"rev": 0, "archived": True, "reopened": True}
            await st.edit(ledger.STORE, key, rev, body)
        updated["undo"] = {"month": choice.month, "rows": backup, "rules": state["rules"], "links": state["links"]}
        result = await st.edit(STORE, KEY, choice.rev, updated)
        return {"rev": result["rev"], "count": len(rows)}


async def forget_rule(month: str, rev: int, key: str) -> dict:
    async with st.atomic():
        state = await _state()
        rows, _ = await _month(month, state)
        target = next((r for r in rows if r["id"] == key), None)
        if rev != state["rev"] or not target or not target["rule"]:
            raise HTTPException(409, "Правило изменилось. Обновите историю")
        group = state["links"].get(target["key"], target["key"])
        rules = {k: v for k, v in state["rules"].items() if k != group}
        backup = {"month": month, "rows": {}, "rules": state["rules"], "links": state["links"]}
        result = await st.edit(STORE, KEY, rev, {"rules": rules, "links": state["links"], "undo": backup})
        return {"rev": result["rev"]}


async def undo_history(month: str, rev: int) -> dict:
    async with st.atomic():
        state = await _state()
        backup = state.get("undo")
        if not _enabled() or not backup or state["rev"] != rev or month != backup["month"]:
            raise HTTPException(409, "Отменить можно только последнее изменение группы")
        report, _ = await _month(month, state)
        if not set(backup["rows"]).issubset({r["id"] for r in report}):
            raise HTTPException(409, "Состав или доступность группы изменились")
        for key, row in backup["rows"].items():
            await st.edit(ledger.STORE, key, row["rev"] + 1, row)
        result = await st.edit(STORE, KEY, rev, {"rules": backup["rules"], "links": backup["links"]})
        return {"rev": result["rev"]}

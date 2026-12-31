"""Строки письма из его сумм: что стоит своей строкой, что лежит внутри главной суммы, куда ложится цитата."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from decimal import Decimal

from dashboard.console.finance.letter_words import CLOCK


def _money(item: dict) -> tuple[str, Decimal]:
    return item["currency"], Decimal(str(item["amount"]))


def _proven(item: dict, quote: dict) -> bool:
    """Цитата повторяет именно это письмо. Чего одна из сторон не называет, то не доказано, день доставки письма не считается."""
    pairs = {k: (item["numbers"][k], quote["numbers"][k]) for k in quote["numbers"]}
    return (_money(item) == _money(quote) and item["kind"] == quote["kind"] != "unknown"
            and item["issuer"] == quote["issuer"] != "" and item["paid_on"] == quote["paid_on"] != ""
            and any(len(a) == 1 and a == b for a, b in (pairs["receipt"], pairs["payment"]))
            and all(a & b for a, b in pairs.values() if a and b) and quote["quote"][0] in item["letter"])


def place_quotes(items: list[dict]) -> list[dict]:
    """Цитата лежит внутри подтверждённой строки той же оплаты (`_proven`) или внутри первой такой же цитаты, иначе она своя строка.

    Подходящая строка должна быть одна: из двух чеков с одним номером выбирать нельзя.
    Решения владельца на место не влияют. Счёт и неподтверждённая сумма цитату не забирают.
    """
    items = [{**i} for i in items]
    direct = [i for i in items if not i["cited"] and not i["inner"]]
    first, times = {}, Counter()
    for item in (i for i in items if i["cited"]):
        same = [i for i in direct if _proven(i, item)]
        home = same[0] if len(same) == 1 and same[0]["classification"] in ("receipt", "refund", "transfer") else None
        if not home and item["issuer"] and CLOCK.search(item["header"]):  # та же цитата — та же шапка с днём, временем и автором, тот же текст и место в нём
            key = (*_money(item), item["kind"], item["header"], *item["quote"])
            times[item["id"].rpartition("-")[0], key] += 1  # две одинаковые строки одного письма — две оплаты
            home = first.setdefault((key, times[item["id"].rpartition("-")[0], key]), item)
        home = home or item
        if not home["lead"]:
            home.update(group=home["id"], lead=True)
        if home is not item:
            item.update(group=home["group"], inner=True)
        item["repeat"] = any(i is not item and _money(i) == _money(item) for i in items)
    return items


def foreign(item: dict) -> list[dict]:
    """Цитаты из других писем внутри строки: у копии письма их может не быть."""
    return [i for i in item.get("others", []) if i["id"].split("-")[1] != item["id"].split("-")[1]]


def fold(items: list[dict], decided: Mapping[str, bool]) -> list[dict]:
    """Строки письма. Явная оплата — всегда своя строка, остальное лежит внутри главной суммы в `others`.

    `decided` — решения из журнала, True у проведённых. Если главную сумму отклонили или её нет, неявные суммы держит строка
    в «Отказах и предложениях», решения она не требует.
    """
    rows = []
    for group in dict.fromkeys(i["group"] for i in items):
        part = [i for i in items if i["group"] == group]
        main = next((i for i in part if i["lead"]), None)
        copies = [i for i in part if main and (i is main or i["inner"] and _money(i) == _money(main) and i["cited"] == main["cited"])]
        lead = next((i for i in copies if decided.get(i["id"])), None)
        # A bill moved no money: one refusal is enough for all copies of its sum.
        if main and not lead and main["id"] not in decided and not (main["kind"] == "bill" and any(i["id"] in decided for i in copies)):
            lead = main
        inner = [i for i in part if i is not lead and (i["inner"] or i is main) and i["id"] not in decided]
        rows += [i for i in part if i is not lead and i not in inner and decided.get(i["id"]) is not False]
        if not lead and inner:
            lead = {**inner.pop(0), "needs_review": False, "leftover": True, "classification": "offer", "proof": "", "twin": "",
                    "title": "Остальные суммы письма", "reason": "Главной оплаты в письме нет или она отклонена"}
        if lead:
            rows.append({**lead, "others": [_public(i) for i in inner]})
    return [{"others": [], **i} for i in rows]


def _public(item: dict) -> dict:
    return {k: v for k, v in item.items() if k not in ("group", "lead", "inner", "cited", "numbers", "quote", "header", "letter", "paid_on", "issuer", "account_key", "cash", "target_key", "target_end", "bank_code", "card", "merchant_ref", "merchant_side", "excerpt")}

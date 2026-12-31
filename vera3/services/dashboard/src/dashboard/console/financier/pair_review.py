"""Оценка групп для Финансиста. Не создаёт связей и не передаёт данные платежей модели."""
from __future__ import annotations

from dashboard.console.finance import ledger, same_purchase


def assess(rows: list[dict]) -> dict[str, dict]:
    """Один вопрос на отмеченную строку. Совпадения суммы или названия счёта недостаточно."""
    questions = [row for row in rows if row.get("asks") == "pair"]
    if not questions:
        return {}
    indexed = {ledger.ref(row): row for row in rows}
    result = {}
    for row in questions:
        key = ledger.ref(row)
        options = sorted({t["ref"] for t in row.get("twins", ())})
        assessment = {"one": key, "options": options, "decision": "owner"}
        other = indexed.get(options[0]) if len(options) == 1 else None
        code = (row.get("bank_code") or "").strip().casefold()
        if (other and code and code == (other.get("bank_code") or "").strip().casefold()
                and {t["ref"] for t in other.get("twins", ())} == {key}
                and not row.get("pair") and not other.get("pair")
                and same_purchase.alike(row, other) and same_purchase.proven_account(row, other)
                and same_purchase.days_apart(row, other) == 0):
            assessment.update(decision="same_candidate", basis="bank_code_account_date_currency_direction_amount")
        result[key] = assessment
    return result

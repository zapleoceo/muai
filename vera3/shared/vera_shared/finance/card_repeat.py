"""Exact card repeats. Never turn an automatic explanation into a training answer."""
from decimal import Decimal

from sqlalchemy import bindparam, text

from vera_shared.finance.recipient_name import identifies, recipient

_FIELDS = """
 t.counterparty_raw AS merchant, src.counterparty_raw AS original, r.pattern,
 t.amount, src.amount AS original_amount, r.explanation AS words"""
_SOURCE = """
 JOIN fin_transactions src ON src.account_id = t.account_id AND src.op_type = 'card'
 AND src.currency = t.currency AND src.amount = t.amount AND src.id <> t.id
 AND r.source_ref LIKE ('tx:' || CAST(src.id AS TEXT) || '@%')
 LEFT JOIN fin_explanations answer ON answer.tx_id = src.id"""
_EXACT = """
 r.exact AND r.op_type = 'card' AND r.account_id = t.account_id AND r.currency = t.currency
 AND r.direction = 'out' AND t.op_type = 'card' AND t.amount < 0
 AND NOT r.archived AND r.revoked_at IS NULL AND r.superseded_by IS NULL
 AND t.at > r.auto_from AND t.at > r.answered_at
 AND CASE WHEN answer.edited_by_owner THEN answer.explanation = r.explanation
 ELSE src.status = 'explained' AND src.explained_by = 'owner' AND src.explanation = r.explanation END"""


def _matches(row) -> bool:
    return (identifies(row.pattern) and Decimal(str(row.amount)) == Decimal(str(row.original_amount))
            and recipient(row.merchant) == recipient(row.original) == recipient(row.pattern))


async def eligible(s, tx_id: int, rule_id: int) -> bool:
    row = (await s.execute(text(
        f"SELECT {_FIELDS} FROM fin_transactions t JOIN fin_explain_rules r ON r.id = :rule"
        f" {_SOURCE} WHERE t.id = :tx AND {_EXACT}"), {"tx": tx_id, "rule": rule_id})).first()
    return row is not None and _matches(row)


async def applied(s, ref: str, hashes: list[str]) -> dict[str, str]:
    """Only an existing, journalled application on the active card counts."""
    rows = await s.execute(text(
        f"SELECT t.external_hash, {_FIELDS} FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
        " JOIN fin_explanations e ON e.tx_id = t.id AND NOT e.edited_by_owner AND e.status = 'explained'"
        " JOIN fin_explain_rules r ON e.rule = ('owner_rule:' || CAST(r.id AS TEXT))"
        f" {_SOURCE} WHERE a.provider_ref = :ref AND t.external_hash IN :hashes AND {_EXACT}"
        " AND e.explained_by = 'owner_rule' AND e.explanation = r.explanation"
        " AND (SELECT j.action FROM fin_auto_journal j WHERE j.tx_id = t.id AND j.rule = e.rule"
        " ORDER BY j.id DESC LIMIT 1) = 'applied'").bindparams(bindparam("hashes", expanding=True)),
        {"ref": ref, "hashes": hashes})
    return {row.external_hash: row.words for row in rows if _matches(row)}

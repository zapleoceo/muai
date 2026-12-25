"""За что пришли или ушли деньги: по словам названия, категории, объяснения и назначения платежа, а не по имени."""
from __future__ import annotations

import re

SALARY, DEBT, REFUND, DIVIDEND, UNSAID = "salary", "debt", "refund", "dividend", ""
PAY = re.compile(r"зарплат\w*|зар[ао]б[оі]тн\w*(?:\s+плат\w*)?|salary|payroll", re.IGNORECASE)
# Порядок важен: «возврат долга» — долг, а не возмещение, «возмещение, не зарплата» — возмещение.
_WORDS = (
    (DEBT, re.compile(r"\b(?:долг(?:а|у|ом|и|ов)?|борг(?:у|ом|и|ів)?)\b|задолжен|заборгован|погаш|\bloan|repay", re.IGNORECASE)),
    (REFUND, re.compile(r"возмещ|компенсац|відшкод|reimburs|возврат|поверненн|refund", re.IGNORECASE)),
    (DIVIDEND, re.compile(r"дивиденд|дивіденд|dividend", re.IGNORECASE)),
    (SALARY, PAY))


_SPENT = re.compile(r"расход|витрат|expense", re.IGNORECASE)


def of(text: str) -> str:
    return next((name for name, words in _WORDS if words.search(text)), UNSAID)


def rest(text: str) -> str:
    """Название без слов о назначении: «Возмещение расходов ACME» → «ACME»."""
    return " ".join(w for w in PAY.sub(" ", text).split() if not of(w) and not _SPENT.search(w))

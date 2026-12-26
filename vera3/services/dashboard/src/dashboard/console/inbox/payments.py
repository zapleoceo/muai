"""Сообщение об оплате: признак для сводки и для штатных уведомлений SePay."""
from __future__ import annotations

import re

from vera_shared.ingest.envelope import message_body

from dashboard.console.inbox.policy import Row

_PAID = re.compile(r"\b(?:оплачено|оплачен[аы]?|оплатил[аи]?|перев[её]л[аи]?|"
                   r"оплата (?:прошла|получена|поступила)|плат[её]ж (?:прош[её]л|получен)|"
                   r"paid|payment received|payment successful)\b", re.I)


def _body(row: Row) -> str:
    return message_body(row.get("content") or "").casefold()


def payment_notice(row: Row) -> bool:
    return row["source"] == "telegram" and bool(_PAID.search(_body(row)))

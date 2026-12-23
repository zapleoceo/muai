"""Economy mode of scheduled duties: server reads before the model, no call for unchanged data.

The list lives in the agent grant (`dep_grant.prefetch`) and is empty by default. Only events
from the schedule use it. Write operations are rejected by the tool flag, never by name.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException

from dashboard.console.department import factories

Row = dict[str, Any]
LIMIT = 12  # reads per scheduled run
ROUNDS = 1  # extra model-requested rounds after the prefetched data
UNCHANGED = "Без изменений: данные совпадают с прошлым запуском. Модель не вызывалась"
EXHAUSTED = "Экономный режим: дополнительный круг операций уже использован"
PREVIOUS = "В conversation твой прошлый отчёт этого процесса. Сообщи, что изменилось, и не повторяй прежнее"
# Time and age do not make the data new: `pulse_at`, `age_s`, `minutes_ago`, `updated` …
_VOLATILE = re.compile(r"(^|_)(at|ts|time|timestamp|date|now|updated|created|seen|checked|generated|"
                       r"age|ago|elapsed|since|uptime|idle|remaining|duration)(_|$)", re.I)
_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$")


def reads(items: list[Row], grants: Row) -> list[Row]:
    """Typed copies of the prefetch list. Any write or ungranted tool refuses the whole list."""
    checked = []
    for item in items:
        args = factories.validate(item["tool"], item.get("args") or {}, document_ids=grants["documents"])
        if factories.is_write(item["tool"]):
            raise HTTPException(409, f"Операция записи не выполняется заранее ({item['tool']})")
        if item["tool"] not in grants["tools"]:
            raise HTTPException(403, "Инструмент не назначен этому агенту")
        checked.append({"tool": item["tool"], "args": args})
    return checked


def stable(data: Any) -> Any:
    """The data without time and age fields; timestamps inside values become one marker."""
    if isinstance(data, dict):
        return {k: stable(v) for k, v in data.items() if not _VOLATILE.search(str(k))}
    if isinstance(data, list):
        return [stable(v) for v in data]
    if isinstance(data, str) and _STAMP.match(data.strip()):
        return "<time>"
    return data


def _essence(tool: str, result: Any) -> Any:
    """What makes the result new. A rolling window that only drops old events is not news."""
    if not isinstance(result, dict):
        return stable(result)
    items = result.get("items")
    if tool == "office.activity" and items:
        # New events fall into the current hour, so the last non-empty hour changes with every one of them.
        return [hour for hour in items if hour["created"] or hour["done"]][-1:]
    if tool == "office.sla" and result.get("latest_at"):
        return [result["latest_at"], stable([result.get("inbox"), result.get("development")])]
    if tool in ("office.queue", "office.executors") and items:
        # Weekly totals and the order of the list move on their own.
        rows = [{k: v for k, v in stable(item).items() if k != "done_7d"} for item in items]
        rest = {k: v for k, v in result.items() if k not in ("items", "hidden_offline")}
        return [stable(rest), sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, default=str))]
    return stable(result)


def fingerprint(row: Row, docs: list[Row]) -> str:
    """Agent settings, documents and prefetched results. Event time is not part of it."""
    results = [{"tool": a["tool"], "args": a["args"], "status": a["status"],
                "result": _essence(a["tool"], a.get("result")), "error": a.get("error")}
               for a in row["actions"] if a.get("prefetch")]
    parts = [row["agent"], row["version"], row["policy_rev"], row["grant_rev"], row["prompt"],
             [[d["id"], d["rev"]] for d in docs], results]
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
                          .encode()).hexdigest()


def memo_key(row: Row) -> str:
    """Hourly copies of one duty share the key, a different task text does not."""
    return str(uuid5(NAMESPACE_URL, json.dumps(["department-prefetch", row["agent"], row["prompt"]],
                                               ensure_ascii=False)))


def note(spent: bool) -> str:
    if spent:
        return "Дополнительный круг операций использован. Верни итог {\"answer\":\"...\"}."
    return ("Сервер заранее выполнил операции чтения, их результаты в history с prefetch=true. "
            "Если данных хватает, сразу верни answer. Разрешён один дополнительный круг операций.")

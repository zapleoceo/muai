"""The common shape of a feedback record: kinds, closed topics, the mask and internal links."""
from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime
from urllib.parse import quote

from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.llm.employee_roles import ROLE_BY_TOOL, ROLES
from vera_shared.redact_view import MASK, redact_view

_TOPICS = {
    "доступ": r"доступ|прав[аоу]|полномоч",
    "маршрут": r"маршрут|назнач|переда|проект|исполнител",
    "сроки": r"сроч|срок|время|опозд|приоритет",
    "стоимость": r"стоимост|дешев|подписк|эконом",
    "финансы": r"плат[её]ж|оплат|ден[еь]|финанс|банк|транзакц",
    "дубликаты": r"повтор|дубл|дважды|одинаков",
    "проверка": r"проверк|проверя|отк\b|тест|качеств",
    "уведомления": r"telegram|телеграм|уведом|отправ|сообщен",
    "обработка входящих": r"игнор|письм|спам|входящ|уточн",
    "результат": r"ответ|кратк|понятн|результат|итог|ссылк",
}
QA_REJECTED, OVERRIDE, ACCEPTED = "qa_rejected", "dispatcher_override", "nightly_accepted"
_PRIVATE = re.compile(
    r"(?i)(?:\S*[@＠]\S+|(?:https?://|tg://|www\.)\S+|(?:[A-Z]:[\\/]|/home/|/Users/)\S+|"
    r"\+?\d(?:[\s.()\-]*\d){3,}|[a-z0-9_-]{24,}|"
    r"(?:пароль|секрет|пин[- ]?код|код подтверждения|токен|password|bearer)\s*[:=]?\s*\S+)")


def _safe(text: str) -> str:
    value = unicodedata.normalize("NFKC", text)
    value = "".join(c for c in value if unicodedata.category(c) != "Cf")
    value = re.split(r"(?im)^\s*(?:>|from:|от:|пересланное сообщение|[- ]*forwarded message)", value, maxsplit=1)[0]
    value = _PRIVATE.sub(MASK, redact_view(value))
    return " ".join(value.split())[:500] or MASK


def _topics(text: str) -> str:
    found = [key for key, pattern in _TOPICS.items() if re.search(pattern, text, re.I)]
    return " · ".join(found)


def _utc(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def _agents(tool: str) -> list[str]:
    if tool in ROLE_BY_TOOL:
        return list(dict.fromkeys((tool, ROLE_BY_TOOL[tool])))
    return [tool] if tool in ROLES else ["dispatcher", "secretary"]


def _row(key, at, kind, project, agent, context, feedback, evidence):
    return {"id": key, "at": at.isoformat() + "Z", "kind": kind,
            "project": inbox_project_key(project), "agents": _agents(agent), "context": context[:240],
            "feedback": _safe(feedback), "evidence": evidence}


def _source_ids(task, refs):
    inputs = [str(ref.get("ref")) for ref in refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"]
    if task.startswith("vera-inbox-"):
        inputs.append(task.removeprefix("vera-inbox-"))
    return {int(value) if value.isdecimal() and len(value) <= 19 and int(value) < 2**63 else 0
            for value in inputs}


def _task_link(room, key):
    if not all(redact_view(s) == s and re.fullmatch(r"[\w.-]{1,128}", s) for s in (room, key)):
        return "#tasks"
    return f"#task:{quote(room, safe='')}:{quote(key, safe='')}"

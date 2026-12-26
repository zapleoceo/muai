"""Виды возврата и разбор записей журнала: что считается доработкой и какая версия сдана.

Правило целиком описано в broker_returns.py, там же журнал читается по порядку событий."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from vera_shared.office.executors.broker_marks import BROKER_PREFIX

#: доработок у одной карточки, кто бы их ни делал; следующая идёт координатору
REWORK_LIMIT = 3
#: агент сторожа (room/watchdog.py): его записи — не возврат на доработку
WATCHDOG = "watchdog"
#: единственный явный признак доработки: так начинается заметка. Смысл других слов Офис не угадывает
REWORK_NOTE = re.compile(r"\s*возврат на доработку:", re.IGNORECASE)
#: та же строка, что пишет broker_progress.publication_line: след сдачи до поля handed
UNCONFIRMED_LINE = "ОТПРАВКА ПРАВОК НЕ ПОДТВЕРЖДЕНА"
_HANDED = re.compile(r"(?:PR (\S+), )?ветка (\S+), SHA ([0-9a-f]{40})")


FROM_BASE = ("Каталог прогона начат с master, прошлых правок в нём нет: сверь их по PR и перенеси нужное. "
             "Офис откроет новый PR и сошлётся в нём на прошлый. Если прошлый PR прочитать нельзя, "
             "напиши об этом в итоге.")


@dataclass(frozen=True)
class Handed:
    """Последняя сданная версия: ветка, её SHA и PR, если его открыли."""
    branch: str | None
    sha: str | None = None
    pr: str | None = None
    session: str | None = None  # сессия CLI, которая это сделала

    @property
    def line(self) -> str:
        return f"PR {self.pr or 'не открыт'}, ветка {self.branch or 'неизвестна'}, SHA {self.sha or 'неизвестен'}"


@dataclass(frozen=True)
class Rework:
    """Задание прогону-доработке: brief пишет Офис, remarks — чужой текст, он идёт блоком данных."""
    brief: str
    remarks: tuple[str, ...] = ()
    replaces: str | None = None  # прежний PR: новый на него сошлётся
    from_base: bool = False  # прошлая ветка уже изменилась под прогоном: начать с основной
    branch: str | None = None  # ветка и коммит прежнего PR, с которых прогон продолжает
    sha: str | None = None
    session: str | None = None  # красный CI: author продолжает свою сессию
    author: str | None = None


def other_agent(agent: str | None) -> bool:
    """Агент, чья запись может вернуть карточку на доработку."""
    return bool(agent) and not agent.startswith(BROKER_PREFIX) and agent != WATCHDOG


def rework_remarks(kind: str, agent: str | None, text: str | None,
                   data: dict[str, Any]) -> str | None:
    """Замечания, с которыми карточку вернули на доработку; None — это не такой возврат."""
    if kind == "qa_rejected":
        return data.get("review")  # без заключения отказ технический: код никто не судил
    if (kind == "released" and other_agent(agent) and data.get("status") == "open"
            and not data.get("executor_quota") and REWORK_NOTE.match(text or "")):
        return text
    return None


def checked_version(data: dict[str, Any], last: Handed | None) -> Handed:
    """Версия, которую сдали в ОТК: её мог дописать и не серверный исполнитель."""
    url = f"https://github.com/zapleoceo/{data.get('repo')}/pull/{data.get('pr')}"
    same = last is not None and (last.pr == url or last.sha == data.get("sha"))
    return Handed(last.branch if last and same else None, data.get("sha"), url)


def same_version(new: Handed, last: Handed | None) -> bool:
    """Тот же код, что сдал исполнитель. Новый SHA в его PR — уже версия того, кто её сдал."""
    if last is None:
        return False
    return new.sha == last.sha if new.sha and last.sha else new.pr == last.pr


def handed_of(data: dict[str, Any] | None, note: str | None) -> Handed | None:
    """Сданная версия из следа прогона, у старых сдач — из заметки освобождения."""
    mark = ((data or {}).get("broker_run") or {}).get("handed")
    if mark:
        return Handed(mark.get("branch"), mark.get("sha"), mark.get("pr"),
                      ((data or {}).get("broker_run") or {}).get("session"))
    found = _HANDED.search(note or "") if UNCONFIRMED_LINE not in (note or "") else None
    return Handed(found[2], found[3], found[1]) if found else None

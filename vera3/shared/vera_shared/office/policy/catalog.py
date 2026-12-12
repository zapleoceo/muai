"""Каталог ограничителей: единственный источник ключей, которые можно переключать.

Добавить ограничитель = правило в rules.py + строка здесь + тест «сработал бы».
Новый ключ появляется в office_guards в режиме observe при первом чтении режимов.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from vera_shared.office.policy import rules
from vera_shared.office.policy.action import GuardAction


@dataclass(frozen=True)
class GuardSpec:
    """enforceable — у правила есть доверенный адаптер: сервер сам видит действие и его
    состояние (не добровольный вопрос исполнителя). Без него enforce не включается: запрет,
    который исполнитель может не спросить, — не защита (Dot #8687). Сейчас таких нет."""
    key: str
    title: str
    why: str
    check: Callable[[GuardAction], str | None]
    enforceable: bool = False


CATALOG: tuple[GuardSpec, ...] = (
    GuardSpec("backup_before_delete", "Бэкап перед удалением",
              "удаление данных без свежего (≤24 ч) бэкапа", rules.backup_before_delete),
    GuardSpec("protected_branch", "Защита ветки",
              "force-push или удаление master/main", rules.protected_branch),
    GuardSpec("sim_live_call_deploy", "Выкат SIM во время звонка",
              "выкат SIM, пока идёт звонок или отправка", rules.sim_live_call_deploy),
    GuardSpec("money_and_secrets", "Деньги и секреты",
              "платежи, чтение секретов, смена учётных данных", rules.money_and_secrets),
    GuardSpec("untrusted_source_effect", "Внешний источник",
              "внешний эффект по задаче из недоверенного источника",
              rules.untrusted_source_effect),
)

GUARD_KEYS: tuple[str, ...] = tuple(g.key for g in CATALOG)


def guard_spec(key: str) -> GuardSpec:
    for spec in CATALOG:
        if spec.key == key:
            return spec
    raise UnknownGuard(key)


class UnknownGuard(KeyError):
    """Ключа нет в каталоге: auth/ACL и прод-проверки сюда не входят и не выключаются."""

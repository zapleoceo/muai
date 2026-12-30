"""Правила принадлежности к проектам — источник истины: папки Telegram + имена.

Чистая логика (без БД), чтобы покрыть тестами. Оркестрация (чтение папок,
запись в project_membership, простановка events.project) — в sync_projects.py.

Дизайн, который просил Дима:
- Папка Telegram «ItStep» → все её чаты = проект itstep.
- Любой чат с «Veranda»/«Веранда» в названии = проект veranda.
- Люди наследуют проект(ы) из чатов, где они участвуют (могут быть в нескольких).
- Почтовый аккаунт *@itstep.org = проект itstep.

Это единственный словарь проектов: триаж (`brain_triage.postprocess`,
схема и промпт) и маршрут голосовых просьб (`voice_help.policy`) берут его
отсюда, а не держат свои копии.
"""
from __future__ import annotations

import functools
import os
import re

#: Закрытый словарь проектов. Порядок значим: так он показывается модели в
#: промпте триажа.
PROJECTS: tuple[str, ...] = ("itstep", "veranda", "family", "personal", "news", "other")
VALID_PROJECTS: frozenset[str] = frozenset(PROJECTS)
# membership only, outside the model's vocabulary
BEER_AI = "beer-ai"
MEMORY_PROJECTS = VALID_PROJECTS | {BEER_AI}

# Репозиторий GitHub (нижний регистр) → проект писем-уведомлений: по тексту
# письма модель путает CI репозитория с рестораном. Stepan — продукт IT STEP,
# veranda_my — система самого ресторана.
GITHUB_REPO_TO_PROJECT: dict[str, str] = {
    "zapleoceo/muai": "other",
    "zapleoceo/aibroker": "other",
    "zapleoceo/sim": "other",
    "zapleoceo/sniffer": "other",
    "zapleoceo/stepan2": "itstep",
    "zapleoceo/veranda_my": "veranda",
}

# Владелец (Дима) — ось всего, из «людей проекта» исключается.
OWNER_TG_ID = int(os.environ.get("OWNER_TELEGRAM_ID", "169510539"))

# Папка Telegram (нижний регистр без пробелов) → проект.
FOLDER_TO_PROJECT: dict[str, str] = {
    "itstep": "itstep",
}

# Проект → подстроки в названии чата (нижний регистр). Union с папками.
NAME_RULES: dict[str, list[str]] = {
    "veranda": ["veranda", "веранда"],
}

# Проект → ILIKE-паттерны по gmail-аккаунту.
ACCOUNT_RULES: dict[str, list[str]] = {
    "itstep": ["%itstep.org%"],
}

# Проект → слова вопроса, по которым поиск понимает «по проекту X». Стемы
# ловят падежи («веранде/веранды»); Джакарта — филиал IT STEP, поэтому
# «в Джакарте» без слова itstep тоже про этот проект.
QUERY_TRIGGERS: dict[str, tuple[str, ...]] = {
    "itstep": ("itstep", "it step", "it-step", "ит степ", "ит-степ",
               "айтистеп", "джакарт", "jakarta", "j branch"),
    "veranda": ("verand", "веранд"),
}

# Проект → подстроки в app/окне ноутбука, кроме NAME_RULES: рабочие системы
# IT STEP (Sintegrum, Jira) открываются в окнах без слова itstep.
APP_RULES: dict[str, tuple[str, ...]] = {
    "itstep": ("itstep", "sintegrum", "jira"),
}


def folder_to_project(folder_title: str | None) -> str | None:
    """Название папки Telegram → проект (или None)."""
    if not folder_title:
        return None
    key = folder_title.strip().lower().replace(" ", "").replace("-", "")
    return FOLDER_TO_PROJECT.get(key)


def match_name(chat_title: str | None) -> str | None:
    """Проект по подстроке в названии чата (первое совпадение)."""
    if not chat_title:
        return None
    low = chat_title.lower()
    for project, subs in NAME_RULES.items():
        if any(s in low for s in subs):
            return project
    return None


def project_key(name: str | None) -> str | None:
    """Имя проекта в любом регистре → ключ словаря (или None).

    Комната пишет проекты с заглавной (`Veranda`, см. docs/office-intake.md),
    словарь — строчными; сравнивать их можно только через этот ключ.
    Хранимые значения не переписываются."""
    key = (name or "").strip().casefold()
    return key if key in VALID_PROJECTS else None


def github_mail_project(repo: str | None, guess: str) -> str:
    """Проект уведомления GitHub поверх ответа модели.

    Без записи в карте гасится только `veranda`: догадку `itstep` нельзя терять,
    от неё зависит, попадёт ли письмо в Офис."""
    mapped = GITHUB_REPO_TO_PROJECT.get((repo or "").casefold())
    if mapped:
        return mapped
    return "other" if guess == "veranda" else guess


def match_context(text: str | None) -> str | None:
    """Проект по подстроке в app/окне: APP_RULES, затем NAME_RULES."""
    low = (text or "").lower()
    for rules in (APP_RULES, NAME_RULES):
        for project, subs in rules.items():
            if any(s in low for s in subs):
                return project
    return None


@functools.cache
def _trigger_re(trigger: str) -> re.Pattern[str]:
    # Начало слова обязательно («edit step» не itstep); конец открыт — стемы
    # «веранд», «джакарт» ловят падежи.
    return re.compile(rf"(?<!\w){re.escape(trigger)}")


def project_from_query(question: str) -> str | None:
    """Проект, упомянутый в вопросе, по QUERY_TRIGGERS (первое совпадение)."""
    low = question.lower()
    for project, triggers in QUERY_TRIGGERS.items():
        if any(_trigger_re(t).search(low) for t in triggers):
            return project
    return None


# Порог -100-префикса супергрупп/каналов: peer -100XXXXXXXXXX хранится то как
# bare XXXXXXXXXX, то как положительное 100XXXXXXXXXX. Сводим к bare.
_SUPERGROUP_PREFIX = 1_000_000_000_000

# SQL-выражение канонизации chat_id (подставляй alias таблицы, напр. 'e').
def chat_id_canon_sql(alias: str = "") -> str:
    p = f"{alias}." if alias else ""
    a = f"ABS(({p}metadata->>'chat_id')::bigint)"
    return f"(CASE WHEN {a} > {_SUPERGROUP_PREFIX} THEN {a} - {_SUPERGROUP_PREFIX} ELSE {a} END)"


def chat_key(chat_id: int | str) -> int:
    """Канонический ключ чата. abs + снятие -100-префикса супергрупп/каналов,
    чтобы формы 3889942420 и 1003889942420 сводились к одному ключу."""
    a = abs(int(chat_id))
    if a > _SUPERGROUP_PREFIX:
        a -= _SUPERGROUP_PREFIX
    return a


def is_owner(sender_id: int | str | None) -> bool:
    if sender_id is None:
        return False
    try:
        return int(sender_id) == OWNER_TG_ID
    except (ValueError, TypeError):
        return False

"""The repository is public: the incoming triage rules hold no names, addresses or phones of people.

Every capitalised word in the rule files must be listed here. A new word that is not a person's name: add it.
A person's name or address: put it into the database record (docs/brain.md, «Личный контекст разбора в базе»).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

VERA3 = Path(__file__).resolve().parents[2]
RULE_FILES = (
    "services/brain-triage/src/brain_triage/prompts.py",
    "services/brain-triage/src/brain_triage/owner_context.py",
    "services/brain-triage/src/brain_triage/project_override.py",
    "services/brain-triage/src/brain_triage/postprocess.py",
    "shared/vera_shared/projects/rules.py",
    "shared/vera_shared/projects/source_identity.py",
    "shared/vera_shared/inbox/policy.py",
)
ALLOWED = set("""
Academy Alerts An Any Branch Called Confirmed Deterministic Director Doc Done Duet False Family From Generic
Gmail Groq House Jakarta Jira Keep Literal Mapping Match Never No None One Open Pattern Policy Portable
Postgres Prod Project Python Re Read Ready Recognize Rules Same Short Sintegrum Slack Sniffer Stepan System
Telegram Test The True Trusted Union Use Veranda Without Za Академия Аккаунт Без Брокер Валидация Вера Веранда
Веру Владелец Всегда Вызывается Вьетнаме Где Действуй Детерминированная Детерминированный Джакарта Джакарте
Дизайн Дима Димы Для Догадка Должность Если Закрытый Запрет Здесь Значения Имя Индонезию Источники Как
Канонический Комната Контекст Личные Личный Любой Люди Между Название Назовите Начало Не Обязательны Одно
Оркестрация Офис Офисе Оценка Папка Передай Побеждает Порог Порядок Почтовый Правила При Проект Пульт Рабочее
Рабочие Разбор Разговор Репозиторий Ручные Сводим Словарь События Стемы Строка Схема Уточни Хранимые Чистая
Шаг Это
""".split())
WORD = re.compile(r"(?<!\w)[A-ZА-ЯЁІЇЄҐ][a-zа-яёіїєґ]+(?!\w)")
ADDRESS = re.compile(r"[\w.+-]+@\w[\w.-]*")
PHONE = re.compile(r"\+\d[\d ()-]{8,}\d")
SERVICE_ADDRESSES = {"notifications@github"}   # GitHub itself, not a person


def personal(text: str) -> set[str]:
    return ((set(WORD.findall(text)) - ALLOWED) | (set(ADDRESS.findall(text)) - SERVICE_ADDRESSES)
            | set(PHONE.findall(text)))


@pytest.mark.parametrize("path", RULE_FILES)
def test_rule_file_has_no_personal_data(path):
    found = personal((VERA3 / path).read_text(encoding="utf-8"))
    assert not found, "new capitalised word, address or phone in a public rule file, see this test's docstring"


@pytest.mark.parametrize("line", [
    "дочь Аглая (family)", "family — Аглая/родители", "Аглаи", "начальник Синицын", "Boss Smithson",
    "p.sinitsyn@example.org", "+10 (000) 000-00-01",
])
def test_a_name_an_address_or_a_phone_in_the_rules_is_found(line):
    source = (VERA3 / RULE_FILES[0]).read_text(encoding="utf-8")
    assert personal(f"{source}\n# {line}\n")

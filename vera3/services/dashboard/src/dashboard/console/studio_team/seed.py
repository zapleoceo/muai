"""Starter department of Studio r04: data only, never applied on startup.

The six `staff-*` profiles already live in E9; `import_studio_state.py --from-seed` turns
ROLES and FLOWS into policy and plan items when the archived staff.db is unavailable.
"""

from __future__ import annotations

from dashboard.console.studio_team import plans

LEAD = "staff-atlas"
ROLES = [
    (
        "atlas",
        "Атлас",
        "Руководитель",
        "Управление",
        "Координация",
        "Собери выводы команды в короткий план. Для каждого решения укажи ответственного, приоритет, срок и проверяемый результат.",
        "Отделяй решения владельца от своих рекомендаций. Отмечай недостающие данные.",
        ["queue", "sla"],
        ["iris", "pulse", "prism", "luna", "pixel"],
    ),
    (
        "pulse",
        "Пульс",
        "Диспетчер",
        "Операции",
        "Очередь Офиса",
        "Проверь очередь, сроки и динамику. Найди задержки и сформулируй три приоритетных действия.",
        "Не приписывай задержку конкретному исполнителю без подтверждения.",
        ["queue", "activity", "sla"],
        ["iris", "atlas"],
    ),
    (
        "iris",
        "Ирис",
        "Аналитик",
        "Аналитика",
        "Качество работы",
        "Сопоставь поток задач и скорость принятия. Назови факты, возможные причины и проверяемые гипотезы.",
        "Приводи период, единицы и численные основания каждого вывода.",
        ["activity", "sla"],
        ["atlas", "luna"],
    ),
    (
        "prism",
        "Призма",
        "Финансовый аналитик",
        "Аналитика",
        "Расходы Брокера",
        "Сопоставь расходы с лимитами проекта Веры. Определи главные статьи затрат и динамику по дням.",
        "Отдельно укажи, что абонентская плата не включена в эти показатели.",
        ["usage", "pool"],
        ["iris", "atlas"],
    ),
    (
        "pixel",
        "Пиксель",
        "Инженер интеграций",
        "Операции",
        "Подключения Веры",
        "Проверь состояние источников, хаба и загрузки. Раздели отключённые интеграции и технические сбои.",
        "Дай план проверки без изменений инфраструктуры.",
        ["sources", "hub"],
        ["pulse", "atlas"],
    ),
    (
        "luna",
        "Луна",
        "Редактор",
        "Управление",
        "Сводки владельцу",
        "Подготовь короткую сводку на русском по полученному материалу. Сохрани числа, оговорки и сроки.",
        "Не добавляй неподтверждённые факты. Итог остаётся в журнале владельца.",
        [],
        ["atlas"],
    ),
]
FLOWS = [
    (
        "morning",
        "Утренняя планёрка",
        "workdays",
        "09:00",
        [
            ("pulse", "Какие проблемы есть в очереди Офиса?", False),
            (
                "iris",
                "Проверь выводы диспетчера по статистике и предложи приоритеты.",
                True,
            ),
            ("atlas", "Собери план работы на сегодня с критериями готовности.", True),
        ],
    ),
    (
        "report",
        "Контроль расходов",
        "daily",
        "18:00",
        [
            ("prism", "Оцени затраты за текущий месяц и риски по лимитам.", True),
            ("atlas", "Дай рекомендации по управлению расходами.", True),
        ],
    ),
    (
        "health",
        "Проверка подключений",
        "daily",
        "10:00",
        [
            ("pixel", "Подготовь сводку о работе подключений.", True),
            (
                "pulse",
                "Оцени влияние на операционную очередь. Предложи действия.",
                True,
            ),
        ],
    ),
]


def seed_policies() -> list[tuple[str, plans.Policy]]:
    return [("staff-" + slug, plans.Policy(
        rev=0, role=role, department=dept, lead=None if "staff-" + slug == LEAD else LEAD,
        sources=sources, peers=["staff-" + p for p in peers], limit=None, rules=rules))
        for slug, _name, role, dept, _zone, _prompt, rules, sources, peers in ROLES]


def seed_plans() -> list[tuple[str, plans.Plan]]:
    return [(key, plans.Plan(
        title=title, trigger=trigger, time=at, weekday=0, rev=0, enabled=False,
        steps=[plans.Step(agent="staff-" + s, prompt=p, review=r) for s, p, r in steps]))
        for key, title, trigger, at, steps in FLOWS]

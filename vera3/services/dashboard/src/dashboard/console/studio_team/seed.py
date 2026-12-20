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


# Preserve r04 seed identities, saved plans and explicit owner edits. Only the
# original first-revision personas receive these role-specific handoff hints.
_GUIDANCE = {
    "atlas": "Объедини дубли и выдели независимые потоки. Для проверки очереди предложи Пульса, причин — Ирис, расходов Брокера — Призму, подключений — Пикселя, подготовки сводки — Луну.",
    "pulse": "Выяви просрочки, дубли, лишнее дробление и свободных исполнителей. Для проверки причин предложи Ирис, для решения по ресурсам — Атласа.",
    "iris": "Если выводы расходятся, опиши способ проверки. Для решения по приоритетам предложи Атласа, для подготовки проверенной сводки — Луну.",
    "prism": "Укажи риски и возможности экономии с сохранением качества. Для перепроверки динамики предложи Ирис, для решения о расходах — Атласа.",
    "pixel": "При сбое предложи Пульса для оценки последствий в очереди, Атласа для координации устранения. Укажи причину, если она подтверждена.",
    "luna": "Сформулируй, что изменилось, где и зачем. Если выводы спорны или требуют решения, верни их Атласу с указанием пробела.",
}


def team_instruction(agent: dict, policy: dict) -> str:
    """Render the live handoff rules without rebinding any saved plan."""
    persona = agent.get("persona") or ""
    peers = policy.get("peers") or []
    for slug, name, role, _, zone, initial, *_ in ROLES:
        if (agent["agent_def_id"] == "staff-" + slug and agent["name"] == name and policy["role"] == role
                and agent["version"] == policy["rev"] == 1 and persona == f"Зона ответственности: {zone}\n{initial}"):
            if slug == "pulse":
                persona = persona.replace("три приоритетных действия", "приоритетные действия по значимости")
            persona += "\n" + _GUIDANCE[slug]
            break
    return (f"{persona}\nРоль: {policy['role']}\n"
            f"Доступные направления передачи: {', '.join(peers) or 'нет'}. "
            "Рекомендуй только доступный переход по плану. Если его нет, оставь вывод в журнале. "
            "Не утверждай, что передача выполнена, пока Студия её не подтвердила.")

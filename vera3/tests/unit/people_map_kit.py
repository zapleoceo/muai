"""Выдуманная карта людей того же размера, что настоящая: для браузерных тестов и снимков."""
from __future__ import annotations

import random
from datetime import timedelta
from typing import Any

from vera_shared.timeutil import utc_naive_now

FIRST = ("Арва Белан Вирта Гальт Дорея Ельмо Жанис Зорен Илея Кайто Лурия Мирон Нелла Орсо Павия "
         "Рунар Селия Тарен Ульма Фарид Хелин Цвета Шанти Эйвар Юнона Ярис").split()
LAST = ("Абрикосов Березняк Ветров Горицвет Дубравин Ежевикин Журавель Зимородок Иволгин Кедров Лунёв "
        "Мятный Норкин Облаков Перелесок Рябинин Снегирь Тополёв Уткин Филинов").split()
CIRCLES = ("Семья", "Кафе у моря", "Академия", "Йога по утрам", "Старый двор", "Коллеги", "Друзья", "Другие люди")
#: Сколько людей каждого круга в каждом кольце; порядок колонок — `CIRCLES`.
RINGS = ((1, 3, 1, 0, 0, 0, 0, 0), (1, 4, 3, 0, 0, 1, 1, 0), (3, 8, 15, 1, 1, 4, 2, 6),
         (0, 22, 21, 3, 5, 13, 2, 34), (0, 67, 58, 2, 1, 145, 55, 686))
DAYS, AGE = (220, 90, 35, 9, 2), (6, 25, 150, 600, 1400)
OWNER = 9000


def people_map() -> dict[str, Any]:
    """Ответ `people/map` вокруг выдуманного владельца."""
    rng, today, people = random.Random(7), utc_naive_now().date(), []
    for ring, row in enumerate(RINGS):
        members = [c for c, count in enumerate(row) for _ in range(count)]
        rng.shuffle(members)
        for circle in members:
            n = len(people)
            last = today - timedelta(days=int(rng.random() ** 2 * AGE[ring]))
            people.append({
                "id": n + 1, "name": f"{FIRST[n * 7 % 26]} {LAST[(n * 11 + n // 20) % 20]}", "username": None,
                "ring": ring, "lifted": False, "circle": circle, "days": max(1, int(DAYS[ring] * (0.6 + rng.random() * 0.8))),
                "first_at": (last - timedelta(days=400)).isoformat(), "last_at": last.isoformat(),
                "role": "работает с" if circle in (1, 2, 5) else None, "has_avatar": n < 40 and n % 3 != 1})
    return {"owner_id": OWNER, "center": {"id": OWNER, "name": "Лев Примеров", "has_avatar": False}, "people": people,
            "circles": [{"name": name, "count": sum(p["circle"] == i for p in people), "other": name == "Другие люди"}
                        for i, name in enumerate(CIRCLES)]}


def neighbour_map(center: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Карта вокруг одного из людей `data`: он знаком с частью тех же людей."""
    near = [p for p in data["people"] if p["id"] != center["id"] and p["id"] % 9 == 0][:60]
    used = sorted({p["circle"] for p in near})
    people = [{**p, "ring": min(4, n // 8), "circle": used.index(p["circle"])} for n, p in enumerate(near)]
    return {"owner_id": data["owner_id"], "center": {k: center[k] for k in ("id", "name", "has_avatar")},
            "people": people, "circles": [{**data["circles"][c], "count": sum(p["circle"] == c for p in near)}
                                          for c in used]}


def person_card(person: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Ответ `people/{id}`: дюжина связей внутри карты и одна с человеком вне её."""
    others = [p for p in data["people"][:150] if p["id"] != person["id"] and (p["id"] + person["id"]) % 11 == 0]
    role = {"predicate": "coworker_of", "label": "работает с", "source": "stated", "rel_ids": [1]}
    links = [{"other_id": p["id"], "other_name": p["name"], "weight": round(0.9 - 0.05 * n, 2), "main": role,
              "also": [], "interaction": {"active_days": 30 - n, "last_at": p["last_at"]}}
             for n, p in enumerate(others)]
    links.append({"other_id": 7777, "other_name": "Гость Издалека", "weight": 0.2, "main": role, "also": [],
                  "interaction": {"active_days": 0, "last_at": None}})
    return {"id": person["id"], "name": person["name"], "type": "person", "username": None, "email": None,
            "profile": [], "aliases": [], "connections": links, "connections_total": len(links),
            "owner_id": data["owner_id"], "owner_name": data["center"]["name"]}

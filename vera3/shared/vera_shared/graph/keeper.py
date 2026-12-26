"""Одно правило «какую карточку оставить» при слиянии дублей.

Оставляем ту, где больше данных: переносить меньше строк, а `merge_entities` меньше
теряет на конфликтующих связях. При равенстве — меньший номер, то есть более старую.

Чем мерить «больше данных», решает вызывающий: у каждого места своя мера, и правило
её не навязывает.

* `collisions.pick_keeper` — вес из `find_email_collisions` (связи и группы, вся история);
* `merge_candidates.recommend_keep` — `data_weight` (алиасы, текущие связи и группы);
* `dupe_actions.heaviest` — `Ent.degree` из среза графа.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TypeVar

T = TypeVar("T")


def choose_keeper(items: Iterable[T], weight: Callable[[T], int],
                  ident: Callable[[T], int]) -> T:
    """Кого оставить: больше `weight`, при равенстве меньше `ident`.

    Полное совпадение веса и номера — первый по порядку. Пустой набор — `ValueError`.
    """
    return min(items, key=lambda item: (-weight(item), ident(item)))

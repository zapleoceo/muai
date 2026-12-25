"""Потолки времени шагов выборки: обычный поиск и живой вызов (`retrieve_only`).

Живой вызов (SIM, голос) ждёт ответа секунды, синтеза в нём нет. Замер на проде
08.12.2026: полнотекст по частым словам («стоит», «купил», «ходил» — десятки
тысяч совпадений, на каждое to_tsvector и ts_rank) 2-8 с, смысловой шаг на
холодном кэше под фильтр автора — до 8 с. Для живого вызова оба шага получают
свой statement_timeout и при превышении деградируют, как при отказе: полнотекст
— до выборки «без слов» (свежее/окно), ANN — до пустой добавки.
В обычном поиске потолок полнотекста тот же, что у смыслового шага: без него
запрос по частым словам съедает общий срок `/search`.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from vera_shared.db import vectors

from brain_search.ann import _db_error_name


@dataclass(frozen=True)
class SearchBudget:
    fts_timeout_ms: int | None = None
    ann_timeout_ms: int | None = None
    #: запас ANN под фильтр вместо `ann.ANN_OVERSAMPLE_SCOPED`
    ann_scoped_k: int | None = None

    @property
    def side_step_ms(self) -> int:
        """Потолок добавок к выборке (человек из вопроса, частоты слов): как у полнотекста, а
        без него — предел смыслового шага, такой же добавки."""
        return self.fts_timeout_ms or vectors.ANN_STATEMENT_TIMEOUT_MS


DEFAULT = SearchBudget(fts_timeout_ms=vectors.ANN_STATEMENT_TIMEOUT_MS)
LIVE = SearchBudget(fts_timeout_ms=2000, ann_timeout_ms=2000, ann_scoped_k=200)

STATEMENT_TIMEOUT_SQL = text("SELECT set_config('statement_timeout', :timeout, true)")


def is_canceled(e: DBAPIError) -> bool:
    """statement_timeout, а не блокировка или обрыв: только он — повод деградировать по бюджету."""
    return _db_error_name(e) == "QueryCanceledError"

"""Отчёт о слиянии: достаточно, чтобы `unmerge` вернул граф как был.

Три вида следов, и этого хватает на любую таблицу:

* `moved`   — строка осталась, но поменяла внешний ключ (колонка и старое значение);
* `updated` — строка-победитель получила новые поля при склейке дубля (`before` и `after`);
* `deleted` — строка удалена целиком (вся строка, чтобы вставить обратно с тем же id).

`event_links` — производные связи с событиями, перешедшие к победителю: только ключи.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase

from vera_shared.graph.merge_codec import row_dict

REPORT_VERSION = 1


def _pk(row: DeclarativeBase) -> str:
    return row.__table__.primary_key.columns.keys()[0]


@dataclass
class MergeReport:
    keep_id: int
    drop_ids: list[int]
    reason: str
    merged_at: str
    keep_before: dict[str, Any] = field(default_factory=dict)
    dropped: list[dict[str, Any]] = field(default_factory=list)
    moved: list[dict[str, Any]] = field(default_factory=list)
    updated: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[dict[str, Any]] = field(default_factory=list)
    created: list[dict[str, Any]] = field(default_factory=list)   # строки, созданные слиянием
    event_links: list[dict[str, Any]] = field(default_factory=list)
    outside: list[dict[str, Any]] = field(default_factory=list)   # ссылки вне графа (`merge_outside`)
    version: int = REPORT_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MergeReport:
        return cls(**data)

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for kind, items in (("moved", self.moved), ("updated", self.updated),
                            ("deleted", self.deleted), ("created", self.created)):
            for item in items:
                key = f"{item['table']}_{kind}"
                out[key] = out.get(key, 0) + 1
        if events := sum(len(group["event_ids"]) for group in self.event_links):
            out["event_entities_moved"] = events
        for table, moved in self._outside_ids().items():
            out[f"{table}_moved"] = len(moved)
        return out

    def _outside_ids(self) -> dict[str, set[Any]]:
        """Перенесённое вне графа по таблицам; факт, где карточка и тема, и автор, считается один раз."""
        out: dict[str, set[Any]] = {}
        for entry in self.outside:
            out.setdefault(entry["table"], set()).update(
                entry.get("ids", ()), entry.get("renamed", {}).values(), entry.get("authors", ()))
        return out


class Recorder:
    """Пишет следы в отчёт; сами изменения делает вызывающий."""

    def __init__(self, report: MergeReport) -> None:
        self.report = report
        self._updated: set[tuple[str, Any]] = set()
        self._rows: list[tuple[dict[str, Any], DeclarativeBase]] = []

    def moved(self, row: DeclarativeBase, column: str, old: Any) -> None:
        pk = _pk(row)
        self.report.moved.append({
            "table": row.__tablename__, "pk": pk, "pk_value": getattr(row, pk),
            "column": column, "old": old,
        })

    def moved_by_keys(self, row: DeclarativeBase, keys: dict[str, Any], column: str,
                      old: Any) -> None:
        """Как `moved`, но для таблицы с составным ключом: строка найдётся по `keys`."""
        self.report.moved.append({"table": row.__tablename__, "keys": keys,
                                  "column": column, "old": old})

    def event_links_moved(self, drop_id: int, keys: Iterable[tuple[str, str, int]]) -> None:
        groups: dict[tuple[str, str], list[int]] = {}
        for role, token, event_id in keys:
            groups.setdefault((role, token), []).append(event_id)
        self.report.event_links += [
            {"entity_id": drop_id, "role": role, "token": token, "event_ids": ids}
            for (role, token), ids in groups.items()]

    def created(self, table: str, keys: dict[str, Any]) -> None:
        """Слияние создало строку: откат её удалит. `keys` — полный первичный ключ."""
        self.report.created.append({"table": table, "keys": keys})

    def deleted(self, row: DeclarativeBase, hidden: dict[str, Any] | None = None) -> None:
        """`hidden` — чем заменить поля, которым не место в журнале."""
        self.report.deleted.append(
            {"table": row.__tablename__, "row": {**row_dict(row), **(hidden or {})}})

    def before_update(self, row: DeclarativeBase, fields: Iterable[str]) -> None:
        pk = _pk(row)
        marker = (row.__tablename__, getattr(row, pk))
        if marker in self._updated:
            return
        self._updated.add(marker)
        entry = {
            "table": row.__tablename__, "pk": pk, "pk_value": getattr(row, pk),
            "before": {k: v for k, v in row_dict(row).items() if k in set(fields)},
        }
        self.report.updated.append(entry)
        self._rows.append((entry, row))

    async def finish(self, s: AsyncSession) -> None:
        """Записать `after`: по нему откат отличит свою правку от более поздней."""
        for entry, row in self._rows:
            if inspect(row).persistent:
                await s.refresh(row)
                entry["after"] = {k: v for k, v in row_dict(row).items() if k in entry["before"]}

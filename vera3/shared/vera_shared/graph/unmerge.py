"""Откат слияния по `MergeReport`.

Возвращает удалённые сущности с прежними id, двигает строки обратно по их
первичным ключам и восстанавливает строку keep. Строки, появившиеся у keep
ПОСЛЕ слияния, остаются у keep: по отчёту не определить, чьи они были. Поля,
которые после слияния поправили, тоже остаются. Пока у keep есть более позднее
слияние, откат отказывает: сначала отменяется оно.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import allow_longer, get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_graph import (
    ConnectionSuppressionRow,
    EntityAliasRow,
    EntityAvatarRow,
    EntityRow,
    IdentityNodeRow,
    MembershipRow,
    MergeSuggestionRow,
    RelationshipRow,
)
from vera_shared.db.models_links import EntityNicknameRow, EventEntityRow, VoiceSpeakerMapRow
from vera_shared.db.models_pair_roles import PairRoleInferenceRow, PairRoleRunRow
from vera_shared.graph.merge import union_attributes
from vera_shared.graph.merge_codec import decode_values, row_dict
from vera_shared.graph.merge_links import MOVE_S
from vera_shared.graph.merge_outside import return_outside_refs
from vera_shared.graph.merge_report import MergeReport
from vera_shared.knowledge.facts_lock import lock_fact_moves
from vera_shared.links.model import MANUAL

CHUNK = 1000

_TABLES: dict[str, type] = {
    "entity_aliases": EntityAliasRow,
    "memberships": MembershipRow,
    "relationships": RelationshipRow,
    "entity_avatars": EntityAvatarRow,
    "identity_nodes": IdentityNodeRow,
    "merge_suggestions": MergeSuggestionRow,
    "connection_suppressions": ConnectionSuppressionRow,
    "entity_nicknames": EntityNicknameRow,
    "voice_speaker_map": VoiceSpeakerMapRow,
    "event_entities": EventEntityRow,
    "pair_role_inferences": PairRoleInferenceRow,
    "pair_role_runs": PairRoleRunRow,
}


class UnmergeError(RuntimeError):
    """Откат невозможен: id занят, нет keep или сначала нужно отменить более позднее слияние."""


async def _set(s: AsyncSession, table: str, pk: str, pk_value: Any,
               values: dict[str, Any]) -> None:
    cls = _TABLES[table]
    await s.execute(update(cls).where(getattr(cls, pk) == pk_value).values(**values))


async def _untouched(s: AsyncSession, upd: dict[str, Any]) -> dict[str, Any]:
    """Прежние поля строки, кроме тех, что поменяли уже после слияния."""
    before, after = upd["before"], upd.get("after")
    if after is not None:
        cls = _TABLES[upd["table"]]
        row = (await s.execute(select(cls).where(getattr(cls, upd["pk"]) == upd["pk_value"])
                               .execution_options(populate_existing=True))).scalar_one_or_none()
        now = row_dict(row) if row is not None else {}
        before = {k: v for k, v in before.items() if k in now and now[k] == after[k]}
    return decode_values(before)


def _refuse_if_merged_later(keep: EntityRow, report: MergeReport) -> None:
    history = [h["id"] for h in (keep.attributes or {}).get("merged_from") or []]
    ours = [n for n, eid in enumerate(history) if eid in report.drop_ids]
    if ours and (later := history[ours[-1] + 1:]):
        raise UnmergeError(
            f"в карточку {report.keep_id} позже влиты {later}: сначала отмените более позднее слияние")


def _restore_attributes(now: dict[str, Any], before: dict[str, Any], merged: dict[str, Any],
                        drop_ids: list[int]) -> dict[str, Any]:
    out = dict(now)
    for key in merged.keys() - {"merged_from"}:
        ours = key not in before or merged[key] != before[key]
        if ours and key in now and now[key] == merged[key]:
            if key in before:
                out[key] = before[key]
            else:
                del out[key]
    history = [h for h in out.pop("merged_from", None) or [] if h["id"] not in drop_ids]
    if history or "merged_from" in before:
        out["merged_from"] = history
    return out


def _restore_keep(keep: EntityRow, report: MergeReport, dropped: list[EntityRow]) -> None:
    """Атрибуты и даты по разнице. Новое имя без `force` не даст затереть `journal.undo`."""
    before = decode_values(report.keep_before)
    keep.name = before["name"]
    attrs = before["attributes"] or {}
    keep.attributes = _restore_attributes(
        dict(keep.attributes or {}), attrs, union_attributes(attrs, dropped), report.drop_ids)
    for column, pick in (("first_seen_at", min), ("last_seen_at", max)):
        merged = pick([before[column], *(getattr(d, column) for d in dropped)])
        if getattr(keep, column) == merged:
            setattr(keep, column, before[column])


async def _set_by_keys(s: AsyncSession, table: str, keys: dict[str, Any],
                       values: dict[str, Any]) -> None:
    cls = _TABLES[table]
    await s.execute(update(cls).where(*(getattr(cls, k) == v for k, v in keys.items()))
                    .values(**values))


async def _drop_pruned_event_link(s: AsyncSession, row: dict[str, Any]) -> None:
    """Событие, на которое ссылалась связь, могли вычистить с тех пор — тогда
    FK не даст вставить строку; в проде для такого случая стоит SET NULL."""
    event_id = row.get("derived_from_event_id")
    if event_id is None:
        return
    if not await _event_exists(s, event_id):
        row["derived_from_event_id"] = None


async def _event_exists(s: AsyncSession, event_id: int) -> bool:
    return (await s.execute(select(EventRow.id).where(EventRow.id == event_id))).first() is not None


async def _pair_exists(s: AsyncSession, row: dict[str, Any]) -> bool:
    """Второго человека пары могли тем временем влить в другого."""
    ends = {row["entity_a"], row["entity_b"]}
    return set((await s.execute(select(EntityRow.id).where(EntityRow.id.in_(ends)))).scalars()) == ends


async def _return_event_links(s: AsyncSession, report: MergeReport) -> None:
    """Производные связи с событиями обратно к удалённой сущности, пачками."""
    if report.event_links:
        await allow_longer(s, statement_s=MOVE_S)
    for group in report.event_links:
        ids = group["event_ids"]
        for start in range(0, len(ids), CHUNK):
            await s.execute(update(EventEntityRow).where(
                EventEntityRow.entity_id == report.keep_id, EventEntityRow.role == group["role"],
                EventEntityRow.token == group["token"], EventEntityRow.source_of_link != MANUAL,
                EventEntityRow.event_id.in_(ids[start:start + CHUNK]))
                .values(entity_id=group["entity_id"]).execution_options(synchronize_session=False))


async def _unmerge(s: AsyncSession, report: MergeReport) -> None:
    await lock_fact_moves(s)
    keep = await s.get(EntityRow, report.keep_id)
    if keep is None:
        raise UnmergeError(f"keep {report.keep_id} уже не существует: если карточку влили в другую, "
                           "сначала отмените то слияние")
    _refuse_if_merged_later(keep, report)
    taken = (await s.execute(select(EntityRow.id).where(
        EntityRow.id.in_(report.drop_ids)))).scalars().all()
    if taken:
        raise UnmergeError(f"id {sorted(taken)} уже заняты — откат затёр бы чужое")

    # Сверяется до возврата строк: сам возврат сдвигает `updated_at`.
    updates = [(upd, await _untouched(s, upd)) for upd in report.updated]
    dropped = [EntityRow(**decode_values(row)) for row in report.dropped]
    s.add_all(dropped)
    await s.flush()

    # Все колонки одной строки — одним UPDATE: пошагово пара (entity_a, entity_b)
    # у предложения на миг совпала бы с чужой и нарушила uq_merge_pair.
    grouped: dict[tuple[str, str, Any], dict[str, Any]] = {}
    for move in reversed(report.moved):
        if "keys" in move:                       # таблица с составным ключом
            # строку после слияния могли отдать другому: возвращается только то, что ещё у keep
            await _set_by_keys(s, move["table"], {**move["keys"], move["column"]: report.keep_id},
                               {move["column"]: move["old"]})
            continue
        grouped.setdefault((move["table"], move["pk"], move["pk_value"]), {})[
            move["column"]] = move["old"]
    for (table, pk, pk_value), values in grouped.items():
        await _set(s, table, pk, pk_value, values)
    for made in report.created:                  # созданное слиянием удаляется до возврата удалённого
        cls = _TABLES[made["table"]]
        await s.execute(delete(cls).where(*(getattr(cls, k) == v for k, v in made["keys"].items())))
    await _return_event_links(s, report)
    await return_outside_refs(s, report)
    for gone in reversed(report.deleted):
        row = decode_values(gone["row"])
        if gone["table"] == "event_entities" and not await _event_exists(s, row["event_id"]):
            continue
        if gone["table"].startswith("pair_role_") and not await _pair_exists(s, row):
            continue
        if gone["table"] == "relationships":
            await _drop_pruned_event_link(s, row)
        s.add(_TABLES[gone["table"]](**row))
        await s.flush()
    for upd, values in updates:
        if values:
            await _set(s, upd["table"], upd["pk"], upd["pk_value"], values)

    _restore_keep(keep, report, dropped)
    await s.flush()


async def unmerge(report: MergeReport | dict[str, Any], *,
                  session: AsyncSession | None = None) -> None:
    rep = report if isinstance(report, MergeReport) else MergeReport.from_dict(report)
    if session is not None:
        await _unmerge(session, rep)
        return
    async with get_session() as s:
        await _unmerge(s, rep)

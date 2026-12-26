"""Слияние без владельца: только пары с доказательством, понемногу и с отменой.

`python -m vera_shared.graph.auto_merge` печатает числа и ничего не меняет. С `--apply` за проход
сливает не больше `MAX_PER_PASS` пар через `apply_merge` (журнал `mcp_audit`, откат `undo`) и отдаёт
догадки агенту в Офис. Запускать с `--apply` только после проверки отчёта claude-duet.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.graph.collision_groups import complete_on_any_database
from vera_shared.graph.collisions import find_email_collisions
from vera_shared.graph.dedup import find_alias_collisions
from vera_shared.graph.dupe_actions import heaviest
from vera_shared.graph.dupe_detect import CHAT_TYPES, detect_migrated_chats, detect_placeholders
from vera_shared.graph.dupe_keys import name_key, org_domain
from vera_shared.graph.dupe_snapshot import Ent, Snapshot, load_snapshot
from vera_shared.graph.guess_handover import hand_over, waiting_guesses
from vera_shared.graph.merge_actions import apply_merge, settled_pairs
from vera_shared.graph.merge_errors import MergeError
from vera_shared.graph.merge_guard import MergeBlocked, merge_blockers
from vera_shared.graph.outside_refs import referenced_outside

log = logging.getLogger(__name__)

MAX_PER_PASS = 20
CLIENT = "auto-merge"


@dataclass(frozen=True)
class Pair:
    kind: str
    keep: int
    drop: int
    reason: str


def _telegram_ids(e: Ent) -> set[str]:
    """Номера Telegram сущности: из алиасов и `attributes.tg_id`, без приставки каналов `-100`."""
    raw = [i.partition(":")[2] for i in e.identifiers("telegram")] + [e.tg_id or ""]
    return {n for n in (i.removeprefix("-100").lstrip("-") for i in raw) if n.isdigit()}


def _pair(kind: str, ents: list[Ent], reason: str) -> Pair:
    keep = heaviest([e for e in ents if e.type in CHAT_TYPES] or ents)
    return Pair(kind, keep.id, next(e.id for e in ents if e is not keep), reason)


def find_pairs(snap: Snapshot, emails: list[dict], usernames: list[dict],
               settled: set[tuple[int, int]]) -> list[Pair]:
    """Пары с доказательством. Одна сущность за проход участвует в одном слиянии."""
    found: list[Pair] = []
    for kind, groups in (("email", emails), ("username", usernames)):
        for group in groups:
            if not complete_on_any_database(group[kind]):
                continue
            ents = [snap.entities[c["id"]] for c in group["candidates"] if c["id"] in snap.entities]
            if kind == "username":   # ник переходит из рук в руки, доказательство — общий номер
                ents = [e for e in ents if _telegram_ids(e)]
            elif group["size"] != 2:
                continue
            if len(ents) != 2:
                continue
            a, b = ents
            if kind == "email":
                if org_domain(group["email"]) and name_key(a.name) and name_key(a.name) == name_key(b.name):
                    found.append(_pair(kind, ents, "один рабочий email и одно имя"))
            elif _telegram_ids(a) & _telegram_ids(b):
                found.append(_pair(kind, ents, "один @username и один номер Telegram"))
    # Случай 1 (только имя) доказательством не считается, это догадка.
    found += [Pair("telegram", a["keep"], a["drop"][0], a["reason"])
              for a in (*detect_placeholders(snap), *detect_migrated_chats(snap))
              if a["action"] == "merge"]
    taken: set[int] = set()
    out: list[Pair] = []
    for pair in found:
        ids = {pair.keep, pair.drop}
        if tuple(sorted(ids)) in settled or ids & taken:
            continue
        taken |= ids
        out.append(pair)
    return out


async def _split(pairs: list[Pair]) -> tuple[list[Pair], int, int]:
    """(можно слить, под защитой, на удаляемую карточку ссылаются вне графа)."""
    free: list[Pair] = []
    protected = referenced = 0
    async with get_session() as s:
        for pair in pairs:
            if await merge_blockers(s, [pair.keep, pair.drop]):
                protected += 1
            elif await referenced_outside(s, pair.drop):
                referenced += 1
            else:
                free.append(pair)
    return free, protected, referenced


async def run(apply: bool = False, limit: int = MAX_PER_PASS) -> dict[str, Any]:
    """Один проход. Без `apply` считает и ничего не пишет. В отчёте нет имён."""
    pairs, protected, referenced = await _split(find_pairs(
        await load_snapshot(), await find_email_collisions(), await find_alias_collisions(),
        await settled_pairs()))
    report: dict[str, Any] = {
        "applied": apply, "would_merge": len(pairs), "by_kind": dict(Counter(p.kind for p in pairs)),
        "protected": protected, "referenced": referenced, "limit": limit, "guesses": len(await waiting_guesses()),
        "audit_ids": [], "failed": [], "guess_task": None, "guess_error": None}
    if not apply:
        return report
    for pair in pairs[:limit]:
        try:
            done = await apply_merge(pair.keep, [pair.drop], f"авто: {pair.reason}", CLIENT)
        except (MergeBlocked, MergeError, SQLAlchemyError, OSError) as error:
            log.warning("авто-слияние %s в %s не выполнено: %s", pair.drop, pair.keep,
                        type(error).__name__)
            report["failed"].append({"keep": pair.keep, "drop": pair.drop,
                                     "error": type(error).__name__})
            continue
        report["audit_ids"].append(done["audit_id"])
    try:
        report["guess_task"] = await hand_over()
    except (SQLAlchemyError, OSError) as error:
        log.warning("догадки не отданы в Офис: %s", type(error).__name__)
        report["guess_error"] = type(error).__name__
    return report


async def _main(apply: bool) -> None:
    await init_engine()
    try:
        print(json.dumps(await run(apply), ensure_ascii=False))
    finally:
        await close_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Слияние людей с доказательством")
    parser.add_argument("--apply", action="store_true", help="слить; без ключа только отчёт")
    asyncio.run(_main(parser.parse_args().apply))

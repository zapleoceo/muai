"""Случай 6: служебный ящик записан человеком → организация с нормальным именем.

Два точных основания, шаблонов нет: ящик уведомлений трекера (`tracker_brand`)
или адрес из списка, который проверил человек. Список приходит файлом при
запуске: репозиторий публичный, настоящих адресов в нём быть не должно.
Обратно в person сущность не вернётся: приём находит её по алиасу адреса и тип
существующей сущности не меняет.
"""
from __future__ import annotations

import json
from pathlib import Path

from vera_shared.graph.dupe_actions import Action, rename_action, retype_action, skip_action
from vera_shared.graph.dupe_snapshot import Ent, Snapshot
from vera_shared.graph.identity_kind import tracker_brand

CASE = 6


def load_confirmed(path: str | Path) -> dict[str, str]:
    """JSON `{"адрес": "имя организации"}` → то же с адресами в нижнем регистре."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("список служебных ящиков: нужен объект {адрес: имя}")
    out: dict[str, str] = {}
    for addr, name in data.items():
        key = addr.strip().lower()
        if key.count("@") != 1 or not all(key.split("@")) or "*" in key:
            raise ValueError(f"список служебных ящиков: {addr!r} — не точный адрес")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"список служебных ящиков: у {addr!r} нет имени организации")
        out[key] = name.strip()
    return out


def _target_names(e: Ent, confirmed: dict[str, str]) -> set[str | None]:
    """Имя для каждого адреса сущности; None — адрес не служебный."""
    return {tracker_brand(m) or confirmed.get(m.strip().lower()) for m in e.identifiers("gmail")}


def detect_service_mailboxes(snap: Snapshot, confirmed: dict[str, str]) -> list[Action]:
    out: list[Action] = []
    for e in sorted(snap.of_type("person", "organization"), key=lambda e: e.id):
        names = _target_names(e, confirmed)
        if not names - {None}:
            continue
        name = next(iter(names)) if len(names) == 1 else None
        if name is None or e.tg_id is not None or any(s != "gmail" for s, _ in e.aliases):
            # у организации чужие адреса — норма (одна на домен), у человека — смесь
            if e.type == "person":
                out.append(skip_action(CASE, [e], "у сущности есть и другие адреса или каналы: "
                                       "внутри может быть живой человек — разобрать руками"))
            continue
        if e.type == "person":
            out.append(retype_action(CASE, e, "organization", "служебный ящик записан человеком"))
        if e.name != name:
            out.append(rename_action(CASE, e, name, "имя служебного ящика вместо имени "
                                     "из заголовка письма"))
    return out

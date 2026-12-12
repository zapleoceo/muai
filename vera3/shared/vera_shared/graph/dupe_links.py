"""Случаи, где тождество доказано полем, а не совпадением имён.

6. HR-лист и профиль Slack пишут человеку `tg_username`; тот же username носит
   отдельная Telegram-сущность. Имена при этом бывают разными («Ruslan Kovtiukh»
   и «Русик»), поэтому сверка по имени такие пары не находит.
7. Общий адрес уведомлений трекера заведён человеком с именем первого, кто
   попал в заголовок «Имя Фамилия (JIRA)», и собирает письма от всех.
"""
from __future__ import annotations

from collections import defaultdict

from vera_shared.graph.dupe_actions import Action, merge_action, rename_action, skip_action
from vera_shared.graph.dupe_snapshot import Ent, Snapshot

TRACKERS = {"jira": "Jira", "confluence": "Confluence"}


def _username(e: Ent, key: str) -> str:
    return str(e.attributes.get(key) or "").strip().lstrip("@").casefold()


def detect_username_links(snap: Snapshot) -> list[Action]:
    claims: dict[str, list[Ent]] = defaultdict(list)
    accounts: dict[str, list[Ent]] = defaultdict(list)
    for e in snap.of_type("person"):
        if claimed := _username(e, "tg_username"):
            claims[claimed].append(e)
        if own := _username(e, "username"):
            accounts[own].append(e)
    out: list[Action] = []
    for username, cards in sorted(claims.items()):
        others = [a for a in accounts.get(username, []) if a not in cards]
        if not others:
            continue
        if len(cards) != 1 or len(others) != 1 or cards[0].tg_id is not None:
            out.append(skip_action(6, [*cards, *others], f"@{username}: несколько кандидатов "
                                   "или у карточки свой Telegram-аккаунт"))
            continue
        out.append(merge_action(6, cards[0], others, f"в HR/Slack-профиле указан @{username} — "
                                "это username Telegram-аккаунта"))
    return out


def tracker_renames(snap: Snapshot, retyped: set[int]) -> list[Action]:
    out: list[Action] = []
    for eid in sorted(retyped):
        e = snap.entities[eid]
        for mail in e.identifiers("gmail"):
            brand = TRACKERS.get(mail.split("@")[0].casefold())
            if brand and e.name != brand:
                out.append(rename_action(7, e, brand, "общий адрес уведомлений носит имя "
                                         "одного из людей"))
                break
    return out

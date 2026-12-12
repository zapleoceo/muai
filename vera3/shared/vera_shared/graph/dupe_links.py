"""Случаи, которые сверка по имени не видит.

6. HR-лист и профиль Slack пишут человеку `tg_username`; тот же username носит
   отдельная Telegram-сущность. Username меняют и переиспользуют, поэтому это
   только КАНДИДАТ на ручную проверку: план его не применяет, а кладёт в очередь
   `merge_suggestions` с устойчивым идентификатором (tg id) и источником.
7. Общий адрес уведомлений трекера заведён человеком с именем первого, кто
   попал в заголовок «Имя Фамилия (JIRA)», и собирает письма от всех.
"""
from __future__ import annotations

from collections import Counter, defaultdict

from vera_shared.graph.dupe_actions import Action, candidate_action, rename_action, skip_action
from vera_shared.graph.dupe_snapshot import Ent, Snapshot
from vera_shared.graph.identity_kind import tracker_brand


def _username(e: Ent, key: str) -> str:
    return str(e.attributes.get(key) or "").strip().lstrip("@").casefold()


def _claim_source(card: Ent) -> str:
    return str(card.attributes.get("hr_source")
               or ("slack" if card.identifiers("slack") else "неизвестен"))


def detect_username_links(snap: Snapshot) -> list[Action]:
    claims: dict[str, list[Ent]] = defaultdict(list)
    accounts: dict[str, list[Ent]] = defaultdict(list)
    for e in snap.of_type("person"):
        if claimed := _username(e, "tg_username"):
            claims[claimed].append(e)
        if own := _username(e, "username"):
            accounts[own].append(e)
    pairs: list[tuple[str, Ent, Ent]] = []
    out: list[Action] = []
    seen: Counter[int] = Counter()
    for username, cards in sorted(claims.items()):
        others = [a for a in accounts.get(username, []) if a not in cards]
        if not others:
            continue
        seen.update(e.id for e in (*cards, *others))
        if (len(cards) != 1 or len(others) != 1 or cards[0].tg_id is not None
                or others[0].tg_id is None):
            out.append(skip_action(6, [*cards, *others], f"@{username}: несколько кандидатов, "
                                   "у карточки свой Telegram-аккаунт или у пары нет tg id"))
            continue
        pairs.append((username, cards[0], others[0]))
    for username, card, account in pairs:
        if seen[card.id] > 1 or seen[account.id] > 1:
            out.append(skip_action(6, [card, account], f"@{username}: пары пересекаются"))
            continue
        out.append(candidate_action(6, card, account, f"@{username} из профиля "
                                    f"({_claim_source(card)}) носит Telegram-аккаунт "
                                    f"tg id {account.tg_id} — проверить руками"))
    return out


def tracker_renames(snap: Snapshot, retyped: set[int]) -> list[Action]:
    """Только для сущности, которая уже организация или становится ею этим планом."""
    out: list[Action] = []
    for e in sorted(snap.entities.values(), key=lambda e: e.id):
        if e.type != "organization" and e.id not in retyped:
            continue
        for mail in e.identifiers("gmail"):
            brand = tracker_brand(mail)
            if brand and e.name != brand:
                out.append(rename_action(7, e, brand, "общий адрес уведомлений носит имя "
                                         "одного из людей"))
                break
    return out

"""Tier исполнителя выводит сервер из явного конфига принципал → tier (room #8791).

OFFICE_EXECUTOR_TIERS=`claude:primary,codex:primary`. Неизвестный принципал получает
UNRANKED: правило не может его назвать, и route() его не ранжирует. Конфиг по умолчанию
пуст — боевых tier пока никто не назначал."""
from __future__ import annotations

import re

from vera_shared import flags

ENV = "OFFICE_EXECUTOR_TIERS"
UNRANKED = "unranked"
_NAME_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_TIER_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


def parse_tiers(raw: str | None) -> dict[str, str]:
    tiers: dict[str, str] = {}
    for entry in (raw or "").split(","):
        if not entry.strip():
            continue
        principal, _, tier = (part.strip() for part in entry.partition(":"))
        if not _NAME_RE.match(principal) or not _TIER_RE.match(tier) or tier == UNRANKED:
            raise ValueError(f"{ENV} entries must look like principal:tier, got {entry!r}")
        if principal in tiers:
            raise ValueError(f"{ENV} lists {principal} twice")
        tiers[principal] = tier
    return tiers


def tier_of(principal: str) -> str:
    return parse_tiers(flags.text(ENV)).get(principal, UNRANKED)

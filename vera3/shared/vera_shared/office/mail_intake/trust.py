"""Границы доверия приёма почты: какие ящики и какие репозитории принадлежат личному Офису.

Ящики — только из env `OFFICE_MAIL_ACCOUNTS` (адресов владельца в коде нет; пусто — приём
ничего не берёт). Репозитории — env `OFFICE_MAIL_REPOS`, по умолчанию три репозитория
личного Офиса; прочие получают сигнал только через ссылки уже существующих карточек.
"""
from __future__ import annotations

import os

ACCOUNTS_ENV = "OFFICE_MAIL_ACCOUNTS"
REPOS_ENV = "OFFICE_MAIL_REPOS"
DEFAULT_REPOS = "zapleoceo/muai,zapleoceo/aibroker,zapleoceo/sim"


def _items(raw: str) -> frozenset[str]:
    return frozenset(a.strip().lower() for a in raw.split(",") if a.strip())


def personal_accounts() -> frozenset[str]:
    return _items(os.environ.get(ACCOUNTS_ENV, ""))


def office_repos() -> frozenset[str]:
    return _items(os.environ.get(REPOS_ENV, "").strip() or DEFAULT_REPOS)


def trusted_mailbox(account: str | None) -> bool:
    return bool(account) and str(account).lower() in personal_accounts()

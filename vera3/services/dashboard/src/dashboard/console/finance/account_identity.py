"""Stable read-side IDs for ledger accounts; names are only unambiguous legacy aliases."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from hashlib import sha256


def account_id(source: str, key: str) -> str:
    return sha256(f"finance-account:v1:{source}:{key}".encode()).hexdigest()


def name_key(owner: str, currency: str, name: str) -> tuple[str, str, str]:
    return owner, currency, name.strip().casefold()


def legacy_id(owner: str, currency: str, name: str) -> str:
    return account_id("ledger", ":".join(name_key(owner, currency, name)))


def sides(row: dict) -> Iterator[tuple[str, str, str, str]]:
    owner = row.get("account_owner") or "self"
    currency = row.get("currency")
    for field, unit in (("account", currency), ("target", row.get("target_currency") or currency)):
        if unit and (name := row.get(field)):
            yield field, owner, unit, name


def snapshot_row(point: dict, currency: str) -> dict:
    """Normalize an explicitly identified snapshot without inferring its identity from the label."""
    row = {**point, "currency": currency}
    if isinstance(mono := point.get("mono"), str) and mono:
        row.update(account_id=account_id("mono", mono), account_source="Mono")
    return row


def keyed_snapshots(settings: list[dict], through: str) -> Iterator[dict]:
    for document in settings:
        for point in document.get("snapshots", []):
            if point["day"] > through or point.get("account_owner") not in (None, "self"):
                continue
            row = snapshot_row(point, document["id"])
            if row.get("account_id") or row.get("account_key"):
                yield row


class Index:
    def __init__(self, rows: Iterable[dict]) -> None:
        # A confirmed provider ID can also address a matching persisted ledger key.
        fields = [(row, field, owner, unit, name) for row in rows
                  if not row.get("archived") and not row.get("reopened") and row.get("kind") != "budget"
                  for field, owner, unit, name in sides(row)]
        self._provider: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for row, field, owner, unit, name in fields:
            if ((key := row.get(f"{field}_key")) and (ident := row.get(f"{field}_id"))
                    and ident not in (legacy_id(owner, unit, name), account_id("ledger-key", f"{owner}:{unit}:{key}"))):
                self._provider[owner, unit, key].add(ident)
        self._names: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for row, field, owner, unit, name in fields:
            if ident := self.declared(row, field, owner, unit, name):
                self._names[name_key(owner, unit, name)].add(ident)

    def declared(self, row: dict, field: str, owner: str, unit: str, name: str) -> str | None:
        value = row.get(f"{field}_id")
        key = row.get(f"{field}_key")
        if key:
            own = account_id("ledger-key", f"{owner}:{unit}:{key}")
            if sources := self._provider.get((owner, unit, key)):
                return next(iter(sources)) if len(sources) == 1 else own
            return value if value and value != legacy_id(owner, unit, name) else own
        return value if value and value != legacy_id(owner, unit, name) else None

    def candidates(self, owner: str, currency: str, name: str) -> set[str]:
        return self._names.get(name_key(owner, currency, name), set())

    def resolve_name(self, owner: str, currency: str, name: str) -> str | None:
        matches = self.candidates(owner, currency, name)
        if len(matches) > 1:
            return None
        return next(iter(matches)) if matches else legacy_id(owner, currency, name)

    def resolve(self, row: dict, field: str, owner: str, unit: str, name: str) -> str | None:
        return self.declared(row, field, owner, unit, name) or self.resolve_name(owner, unit, name)

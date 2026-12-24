"""Токены карточки по квитанциям: этап, агент, модель, аккаунт и тариф. Неизвестное не становится нулём."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from vera_shared.llm.agent_registry import CATALOG
from vera_shared.llm.usage_receipts import (
    billing_evidence,
    whole_input,
)
from vera_shared.room.session_runs import OPERATION as SESSION

from dashboard.console.office_telemetry_timing import agent_label

INTAKE, PM, WORK, REWORK, QA = STAGES = ("intake", "pm", "work", "rework", "qa")
RUN = "office-run"
OPERATIONS = {"server-dispatcher": INTAKE, "media_vision": INTAKE, "rel_verify": INTAKE,
              "office.pm": PM, "office-qa": QA, RUN: WORK, SESSION: WORK}
Row = dict[str, Any]


@dataclass(frozen=True)
class Receipt:
    """One line of usage_log that surely belongs to the card. A CLI run has one receipt with its subagents."""

    key: str
    at: datetime
    operation: str
    provider: str
    account: str | None
    tokens_in: int
    tokens_out: int
    latency_ms: int | None
    success: bool
    meter: Row

    @property
    def counted(self) -> bool:
        return bool(self.meter.get("counted", bool(self.tokens_in or self.tokens_out)))

    @property
    def input(self) -> int:
        return whole_input(self.tokens_in, self.provider, self.meter)[0]

    @property
    def input_min(self) -> bool:
        """A part of the cache is missing from the input, so it is a lower bound."""
        return self.counted and whole_input(self.tokens_in, self.provider, self.meter)[1]


def stage_of(operation: str, at: datetime, rework_since: datetime | None, named: str | None = None) -> str:
    """Work after the first refusal of the reviewer or the first failed run is a repeat. A session names its stage itself."""
    stage = named or OPERATIONS[operation]
    return REWORK if stage == WORK and rework_since is not None and at > rework_since else stage


def tool_name(tool: str | None, operation: str = "") -> str:
    """A receipt without an agent is named by its operation, if the registry knows it."""
    if tool is None:
        tool = next((key for key, entry in CATALOG.items() if entry[1] == operation), None)
    if tool == "D1":
        return CATALOG["dispatcher"][0]
    return CATALOG[tool][0] if tool in CATALOG else agent_label(tool)


def _add(row: Row, field: str, value: float | None) -> None:
    if value is not None:
        row[field] = (row[field] or 0) + value


def token_rows(receipts: Iterable[Receipt], rework_since: datetime | None = None,
               shared: Collection[str] = ()) -> list[Row]:
    """The same receipt read twice is counted once. Cache is a part of the input and is never added to it.

    A row is `uncertain` if one of its receipts is in `shared`: another card may hold the same tokens."""
    rows: dict[tuple[Any, ...], Row] = {}
    for receipt in {r.key: r for r in receipts}.values():
        meta = receipt.meter
        billing, billed = billing_evidence(meta, receipt.provider)
        ident = {"stage": stage_of(receipt.operation, receipt.at, rework_since, meta.get("stage")),
                 "agent": tool_name(meta.get("agent"), receipt.operation), "model": meta.get("served"),
                 "account": receipt.account, "billing": billing}
        row = rows.setdefault(tuple(ident.values()), {
            **ident, "calls": 0, "counted": 0, "failed": 0, "input": None, "cache": None, "output": None,
            "usd": None, "model_ms": None, "uncertain": False, "input_min": False})
        row["calls"] += 1
        row["uncertain"] |= receipt.key in shared
        row["input_min"] |= receipt.input_min
        row["failed"] += int(not receipt.success)
        _add(row, "usd", billed)
        if receipt.operation != RUN and meta.get("timed"):  # a run is timed with its queue
            _add(row, "model_ms", receipt.latency_ms)
        if receipt.counted:
            row["counted"] += 1
            _add(row, "input", receipt.input)
            _add(row, "output", receipt.tokens_out)
            cache = meta.get("cache")
            if type(cache) is int and cache >= 0:
                _add(row, "cache", cache)
    return list(rows.values())


def merge_rows(rows: Iterable[Row], *keys: str) -> list[Row]:
    """Sum the rows that agree on `keys`, the largest first. A sum of unknown values stays unknown."""
    merged: dict[tuple[Any, ...], Row] = {}
    for row in rows:
        ident = tuple(row[k] for k in keys)
        target = merged.setdefault(ident, {
            **dict(zip(keys, ident, strict=True)), "calls": 0, "counted": 0, "failed": 0, "input": None,
            "cache": None, "output": None, "usd": None, "model_ms": None,
            "uncertain": False, "input_min": False})
        target["uncertain"] |= row["uncertain"]
        target["input_min"] |= row["input_min"]
        for field in ("calls", "counted", "failed", "input", "cache", "output", "usd", "model_ms"):
            _add(target, field, row[field])
    for row in merged.values():
        row["total"] = None if row["input"] is None else row["input"] + row["output"]
    return sorted(merged.values(), key=lambda r: -(r["total"] or 0))


def token_total(rows: Iterable[Row]) -> Row:
    found = merge_rows(rows)
    return found[0] if found else {"calls": 0, "counted": 0, "failed": 0, "input": None, "cache": None,
                                   "output": None, "usd": None, "model_ms": None, "uncertain": False, "input_min": False,
                                   "total": None}

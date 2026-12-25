"""Таблица переходов карточки: каждый разрешённый и каждый запрещённый переход, документ и единственность записи."""
from __future__ import annotations

import ast
import re
from datetime import datetime
from pathlib import Path

import pytest
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_status import (
    FINAL_STATUSES,
    HELD_STATUSES,
    LIVE_STATUSES,
    RELEASE_STATUSES,
    STATUSES,
)
from vera_shared.room.transitions import (
    DEVICE,
    HANDOFF,
    LEASE,
    SESSION,
    By,
    ForbiddenTransition,
    give_lease,
    move,
    return_to_queue,
)

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 26, 12, 0)
LIVE = "open in_progress blocked"
EXPECTED = {
    "claim": ("open", "in_progress"),
    "handoff_accept": ("open", "in_progress"),
    "late_renewal": ("open", "in_progress"),
    "holder": (LIVE, "in_progress blocked"),
    "release": (LIVE, "open done blocked"),
    "question": (LIVE, "blocked"),
    "answer_ack": ("blocked", "in_progress"),
    "receipt": (LIVE, "done"),
    "cancel": (LIVE, "cancelled"),
    "voice_denied": (LIVE, "cancelled"),
    "answer_requeue": (LIVE, "open"),
    "watchdog": (LIVE, "open"),
    "janitor": (LIVE, "open"),
    "pm_recovery": (LIVE, "open"),
    "executor_forgotten": (LIVE, "open"),
    "owner_continue": (LIVE, "open"),
    "owner_start": (LIVE, "open"),
}


def card(status: str = "in_progress") -> RoomTaskRow:
    return RoomTaskRow(room="t", task_id="x", status=status, fencing_token=4, lease_holder="claude",
                       lease_until=NOW, holder_session="s", holder_account="a", holder_instance="i",
                       holder_epoch=2, pending_handoff_to="codex", next_checkpoint_at=NOW)


@pytest.mark.parametrize("by", list(By))
@pytest.mark.parametrize("before", STATUSES)
@pytest.mark.parametrize("after", STATUSES)
def test_every_transition_is_allowed_or_refused_as_the_table_says(by, before, after):
    sources, targets = (part.split() for part in EXPECTED[by.value])
    row = card(before)
    if before in sources and after in targets:
        assert move(row, after, by=by) == before and row.status == after
        return
    with pytest.raises(ForbiddenTransition):
        move(row, after, by=by)
    assert row.status == before


def test_a_final_card_never_changes_and_unknown_status_is_refused():
    assert set(EXPECTED) == {by.value for by in By}
    for sources, _ in EXPECTED.values():
        assert not set(sources.split()) & set(FINAL_STATUSES)
    with pytest.raises(TaskBusy):  # вызывающие уже отвечают на этот отказ
        move(card(), "development", by=By.HOLDER)


def test_status_groups_are_parts_of_the_five_statuses():
    assert set(LIVE_STATUSES) | set(FINAL_STATUSES) == set(STATUSES) and len(STATUSES) == 5
    assert set(HELD_STATUSES) < set(LIVE_STATUSES) and set(RELEASE_STATUSES) < set(STATUSES)


def test_return_to_queue_erases_only_what_it_is_told():
    row = card()
    assert return_to_queue(row, by=By.WATCHDOG, reset=(*LEASE, *HANDOFF), now=NOW) == "in_progress"
    assert (row.status, row.lease_holder, row.lease_until, row.pending_handoff_to) == ("open", None, None, None)
    assert (row.holder_session, row.holder_instance, row.next_checkpoint_at) == ("s", "i", NOW)
    assert row.updated_at == NOW and row.fencing_token == 4


def test_a_refused_return_changes_nothing():
    row = card("done")
    with pytest.raises(ForbiddenTransition):
        return_to_queue(row, by=By.JANITOR, reset=LEASE, now=NOW)
    assert row.status == "done" and row.lease_holder == "claude"


def test_a_new_lease_replaces_the_holder_and_its_token():
    row = card()
    give_lease(row, "codex", until=NOW, session=None, account=None, instance="j", epoch=1)
    assert (row.lease_holder, row.fencing_token) == ("codex", 5)
    assert [getattr(row, name) for name in (*SESSION, *DEVICE)] == [None, None, "j", 1]


def test_document_lists_the_same_transitions():
    text = (ROOT / "docs" / "room-transitions.md").read_text(encoding="utf-8")
    rows = {m[1]: (m[2], m[3]) for m in re.finditer(r"^\| `(\w+)` \|[^|]*\| ([^|]+) \| ([^|]+) \|", text, re.M)}
    parse = {by: tuple(set(re.findall(r"`(\w+)`", cell)) for cell in cells) for by, cells in rows.items()}
    assert parse == {by: tuple(set(cell.split()) for cell in cells) for by, cells in EXPECTED.items()}


FIELDS = {"lease_holder", *SESSION, *DEVICE, *HANDOFF}
CARD_NAMES = {"row", "task", "card", "mate"}


def _targets(node: ast.AST) -> list[ast.Attribute]:
    found = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(
        node, (ast.AugAssign, ast.AnnAssign)) else []
    return [part for target in found for part in ast.walk(target) if isinstance(part, ast.Attribute)]


def test_nobody_writes_the_lease_or_status_past_the_shared_functions():
    past = []
    for path in [*(ROOT / "shared").rglob("*.py"), *(ROOT / "services").rglob("*.py")]:
        source = path.read_text(encoding="utf-8")
        if path.name == "transitions.py" or not re.search(r"RoomTaskRow|_locked\(|held_row\(", source):
            continue
        for node in ast.walk(ast.parse(source)):
            if "acked_at" in {target.attr for target in _targets(node)}:
                continue  # строка вопроса, не карточки
            for target in _targets(node):
                name = target.value.id if isinstance(target.value, ast.Name) else ""
                keeps = isinstance(node, ast.Assign) and isinstance(node.value, ast.BoolOp)  # уточняет подпись
                offers = target.attr in HANDOFF and isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
                if name in CARD_NAMES and not offers and (target.attr in FIELDS and not keeps or target.attr == "status"):
                    past.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno} {name}.{target.attr}")
    assert past == ["shared/vera_shared/room/late_renewal.py:%d row.lease_holder" % line for line in _regained()]


def _regained() -> list[int]:
    """`regain` возвращает карточку прежнему держателю, номер аренды при этом не растёт."""
    lines = (ROOT / "shared/vera_shared/room/late_renewal.py").read_text(encoding="utf-8").splitlines()
    return [n for n, line in enumerate(lines, 1) if "row.lease_holder, row.lease_until = agent, None" in line]

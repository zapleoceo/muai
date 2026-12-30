"""Who decides: the kind of a question, named by the one who asks. The only list of the kinds.

Words alone do not tell a matter of the owner from a technical detail. So the executor names the kind in `ask_owner`
and the dispatcher names it in its verdict. The words of `pm_consent` stay the lower bound: a kind may only add a
question to the owner, `work` never takes one away from him. No kind: the words alone decide, as before.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Literal, get_args

#: Legacy labels remain readable; only deletion and access require owner consent.
Step = Literal["payment", "new_person", "deletion", "access"]
Kind = Literal[Step, "personal", "choice", "work"]
STEPS: tuple[str, ...] = ("deletion", "access")
KINDS: tuple[str, ...] = get_args(Kind)
WORK = "work"
OWNER_KINDS = tuple(kind for kind in KINDS if kind not in (WORK, "payment", "new_person"))
#: The same words for the tools, the model and the cards.
LABELS = {"payment": "деньги", "new_person": "сообщение человеку", "deletion": "необратимое удаление",
          "access": "доступ или секрет", "personal": "личное", "choice": "выбор владельца", WORK: "рабочее уточнение"}
GUIDE = ", ".join(f"{kind} ({label})" for kind, label in LABELS.items())


def known(value: object) -> str | None:
    """A kind of the list or None. A model may answer anything, an unknown word means that nothing is named."""
    kind = value.strip().casefold() if isinstance(value, str) else None
    return kind if kind in KINDS else None


def for_owner(kinds: Iterable[str | None]) -> bool:
    """One kind of the owner is enough, a later `work` does not cancel it."""
    return any(kind in OWNER_KINDS for kind in kinds)

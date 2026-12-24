"""How many related cards a session leads at once. It says so one time, the server remembers it.

Only a session that has itself passed `batch` in this registration gets several cards. A client that knows
nothing about batches never passes it, so it gets one card and nothing is locked behind its back."""
from __future__ import annotations

from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.batches import batch_mode

KEY = "_batch_capacity"
#: the only text that tells a session how to get batches
INVITATION = (
    "Чтобы вести несколько смежных карточек, один раз передай в room_task_next batch=<сколько карточек>. "
    "Сервер запомнит число до новой регистрации, дальше подбор и без параметра даёт пачку: "
    "номера захвата и порядок в batch.cards, тексты в batch.tasks. Пока число не названо, выдаётся одна карточка.")


def invited(text: str) -> str:
    """The text of a normal step, with the invitation only while batches are really given."""
    return f"{text.rstrip('.')}. {INVITATION}" if batch_mode() == "on" else text


def settle(row: RoomLeaseInstanceRow, asked: int | None) -> int | None:
    """The number for this request: the one in it, otherwise the one named before in the same epoch.

    row: the instance under its lock. The number is stored as named, `batch_limit` lowers it for each batch."""
    if batch_mode() != "on":
        return asked
    info = row.client_info or {}
    known = info.get(KEY)
    known = known["cards"] if isinstance(known, dict) and known.get("epoch") == row.epoch else None
    if asked and asked != known:
        row.client_info = {**info, KEY: {"epoch": row.epoch, "cards": asked}}
    return asked or known

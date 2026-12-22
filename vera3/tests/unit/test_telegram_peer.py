"""Regression for the same bare Telegram id on two separate accounts."""
from __future__ import annotations

import json
import sqlite3

from vera_shared.telegram_peer import chat_filter, marked_chat_id, peer_sql


def test_telegram_ambiguous_id_is_not_a_private_chat() -> None:
    samples = [
        ({}, None),
        ({"chat_kind": "group"}, None),
        ({"chat_type": "other"}, None),
        ({"chat_type": "user"}, 21),
        ({"chat_kind": "private"}, 21),
        ({"chat_type": "chat"}, -21),
        ({"chat_type": "chatfull", "chat_kind": "private"}, -21),
        ({"chat_type": "channel"}, -1000000000021),
        ({"chat_type": "channelforbidden", "chat_kind": "private"}, -1000000000021),
        ({"chat_id": -21}, -21),
        ({"chat_id": -1000000000021}, -1000000000021),
    ]
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE events (account TEXT, n INT, metadata TEXT)")
    for account in ("a", "b"):
        for n, (fields, expected) in enumerate(samples):
            meta = {"chat_id": 21, **fields}
            assert marked_chat_id(meta) == expected
            db.execute("INSERT INTO events VALUES (?,?,?)", (account, n, json.dumps(meta)))
    for account in ("a", "b"):
        for key in (21, -21, -1000000000021):
            scope, args = chat_filter(key)
            got = db.execute(f"SELECT account,n FROM events WHERE account = :acc AND {scope}",
                             {**args, "acc": account}).fetchall()
            assert got == [(account, n) for n, (_, v) in enumerate(samples) if v == key]
        for alias in (False, True):
            table = "events e" if alias else "events"
            rows = db.execute(f"SELECT {peer_sql(aliased=alias)} FROM {table} "
                              "WHERE account = ? ORDER BY n", (account,)).fetchall()
            assert rows == [(str(v) if v else None,) for _, v in samples]
    db.close()

"""Разбор писем вне цикла событий и только один раз: неизменившееся письмо второй раз не читается."""
from __future__ import annotations

import asyncio
import hashlib
import pickle
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from threading import Lock

KEEP = 10_000
_known: OrderedDict[bytes, bytes] = OrderedDict()
_lock = Lock()


def _items(rows: Sequence[Mapping], parse: Callable[[dict], list[dict]], context: bytes) -> dict[int, list[dict]]:
    found = {}
    for row in rows:
        body = dict(row)
        key = hashlib.sha256(context + repr(sorted(body.items())).encode("utf-8", "surrogatepass")).digest()
        with _lock:
            packed = _known.get(key)
        if packed is None:
            packed = pickle.dumps(parse(body))
            time.sleep(0)  # между письмами уступаем интерпретатор: экраны не ждут весь месяц
        with _lock:
            _known[key] = packed
            _known.move_to_end(key)
            while len(_known) > KEEP:
                _known.popitem(last=False)
        found[body["id"]] = pickle.loads(packed)  # своя копия: строки дальше складываются на месте
    return found


async def parsed(rows: Sequence[Mapping], parse: Callable[[dict], list[dict]], *context: object) -> dict[int, list[dict]]:
    """Операции каждого письма. `context` — всё, от чего кроме самого письма зависит `parse`."""
    return await asyncio.to_thread(_items, rows, parse, repr(context).encode()) if rows else {}

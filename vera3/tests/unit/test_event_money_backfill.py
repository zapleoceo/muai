"""Дозаполнение event_money, общий лок дозаполнителей, PDF и запасной путь tx_repo (V2)."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import ProgrammingError
from vera_shared.attachment_text import attachment_text
from vera_shared.money import backfill
from vera_shared.money.facts import MAX_FACTS, extract_facts

AT = datetime(2026, 12, 1, 10, 0)


def _pdf(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offs)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)
    return out


def test_pdf_text_is_read():
    assert "Total 99 USD" in (attachment_text("inv.pdf", "application/pdf", _pdf("Total 99 USD")) or "")


def test_facts_cap_and_unparsable_amounts():
    body = "---\n" + " ".join(f"{i} USD" for i in range(1, MAX_FACTS + 30))
    assert len(extract_facts(body)) == MAX_FACTS
    assert extract_facts("---\n$0") == []  # нулевая сумма не факт


class _Res:
    def __init__(self, rows=(), rowcount=1):
        self.rows, self.rowcount = list(rows), rowcount

    def all(self):
        return self.rows

    def scalar(self):
        return self.rows[0] if self.rows else None


class _Session:
    def __init__(self, pages):
        self.pages, self.saved, self.commits = pages, [], 0

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        if sql.startswith("SELECT id, occurred_at"):
            self.last_params = params
            return _Res(self.pages.pop(0) if self.pages else [])
        self.saved.append(params)
        return _Res()

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_backfill_run_dry_and_apply(monkeypatch):
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","me@x"]]')
    rows = [(1, AT, "---\nоплата $10"), (2, AT, "---\nбез сумм"), (3, AT, "---\n5 EUR и 7 EUR")]

    def patch(pages):
        s = _Session(pages)

        @asynccontextmanager
        async def get_session():
            yield s
        monkeypatch.setattr(backfill, "get_session", get_session)
        return s

    s = patch([rows, []])
    dry = await backfill.run(False, pause=0)
    assert (dry.scanned, dry.with_money, dry.facts, dry.added, dry.last_id) == (3, 2, 3, 0, 3)
    assert s.saved == [] and s.last_params["project"] == "personal"

    s = patch([rows, []])
    done = await backfill.run(True, pause=0)
    assert done.added == 3 and s.commits == 1 and len(s.saved) == 3

    s = patch([rows, rows])
    limited = await backfill.run(False, batch=3, limit=3, pause=0)
    assert limited.scanned == 3

    monkeypatch.delenv("VERA_FINANCE_SOURCES")
    assert (await backfill.run(True, pause=0)).scanned == 0  # без личных каналов ничего не берём


@pytest.mark.asyncio
async def test_exclusive_backfill_blocks_second_run(monkeypatch):
    from vera_shared import backfill_lock

    state = {"held": False, "log": []}

    class Conn:
        async def execute(self, stmt, params=None):
            sql = str(stmt)
            state["log"].append(sql)
            if "pg_try_advisory_lock" in sql:
                got = not state["held"]
                state["held"] = True
                return _Res([got])
            state["held"] = False
            return _Res()

    class Engine:
        @asynccontextmanager
        async def connect(self):
            yield Conn()

    monkeypatch.setattr(backfill_lock, "get_engine", lambda: Engine())
    async with backfill_lock.exclusive_backfill():
        with pytest.raises(backfill_lock.BackfillBusy):
            async with backfill_lock.exclusive_backfill():
                pass
    assert state["held"] is False  # лок снят после выхода


@pytest.mark.asyncio
async def test_tx_rows_fall_back_to_text_without_event_money_table(monkeypatch):
    from brain_search.context import tx_repo

    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","me@x"]]')
    row = (5, "gmail", AT, "---\n$10", "a")

    class S:
        def begin_nested(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, stmt, params):
            if "event_money" in str(stmt):
                raise ProgrammingError("s", {}, Exception("no table"))
            return [row]

    got = await tx_repo.rows_with_amount(S(), Decimal("10"), AT, AT)  # type: ignore[arg-type]
    assert [r.id for r in got] == [5]


def test_attachment_text_strips_nul_bytes():
    got = attachment_text("a.txt", "text/plain", b"Total\x00 10 USD\x00")
    assert got == "Total 10 USD" and "\x00" not in got
    assert attachment_text("b.txt", "text/plain", b"\x00\x00") is None

"""Денежные факты событий (V2): извлечение, текст вложений, запись, разбор вложений Gmail."""
from __future__ import annotations

import os
from datetime import datetime
from decimal import Decimal

import pytest

os.environ.setdefault("GMAIL_CLIENT_ID", "test-cid")
os.environ.setdefault("GMAIL_CLIENT_SECRET", "test-secret")

from ingestor_gmail.attachments import (
    apply_blocks,
    attachment_blocks,
    attachment_parts,
)
from sqlalchemy import func, select
from vera_shared.attachment_text import (
    ATTACHMENT_OPEN,
    attachment_block,
    attachment_text,
    is_readable,
)
from vera_shared.db.models import EventRow
from vera_shared.db.models_money import EventMoneyRow
from vera_shared.ingest import event_values
from vera_shared.money.fact_store import save_facts
from vera_shared.money.facts import extract_facts

AT = datetime(2026, 12, 1, 10, 0)


def test_facts_amount_currency_and_origin():
    body = ("Author: A [counterparty]\nFrom: a@x\n---\nОплатил $1,500 за проект.\n"
            "--- attachment: invoice.pdf ---\nTotal 2 300 грн\n"
            "--- recognized photo ---\nЧек: 250000₫")
    got = {(f.amount, f.currency, f.origin) for f in extract_facts(body)}
    assert got == {(Decimal("1500.00"), "USD", "text"), (Decimal("2300.00"), "UAH", "attachment"),
                   (Decimal("250000.00"), "VND", "media")}


def test_facts_header_ignored_dedup_and_excerpt_masks_card():
    body = "Subject: $99\n---\nперевод 100 usd, ещё раз 100 USD, карта 4111 1111 1111 1111"
    facts = extract_facts(body)
    assert [(f.amount, f.currency) for f in facts] == [(Decimal("100.00"), "USD")]
    assert extract_facts("") == [] and extract_facts("без сумм") == []


def test_attachment_text_formats():
    assert attachment_text("a.txt", "text/plain", "Итого: 10 USD\n\n".encode()) == "Итого: 10 USD"
    assert attachment_text("p.html", "text/html", b"<style>x{}</style><b>Pay 5 EUR</b>") == "Pay 5 EUR"
    assert attachment_text("bad.pdf", "application/pdf", b"not a pdf") is None
    assert attachment_text("a.zip", "application/zip", b"PK") is None
    assert attachment_text("big.txt", "text/plain", b"x" * (9 * 1024 * 1024)) is None
    assert attachment_block("a\nb.txt", "t") == "\n--- attachment: a b.txt ---\nt"


def test_is_readable_decides_before_download():
    assert is_readable("a.PDF", "", 100) and is_readable("x", "text/csv", None)
    assert not is_readable("a.pdf", "application/pdf", 20 * 1024 * 1024)
    assert not is_readable("photo.jpg", "image/jpeg", 10)


def test_gmail_attachment_parts_and_apply_blocks():
    payload = {"mimeType": "multipart/mixed", "body": {}, "parts": [
        {"mimeType": "text/plain", "filename": "", "body": {"data": "eA"}},
        {"mimeType": "application/pdf", "filename": "inv.pdf", "body": {"attachmentId": "A1", "size": 5}},
        {"mimeType": "multipart/related", "body": {}, "parts": [
            {"mimeType": "image/png", "filename": "s.png", "body": {"attachmentId": "A2"}}]}]}
    parts = attachment_parts(payload)
    assert [(p.name, p.attachment_id, p.size) for p in parts] == [
        ("inv.pdf", "A1", 5), ("s.png", "A2", None)]
    spec = {"content_text": "x", "metadata_": {}}
    apply_blocks(spec, "\n--- attachment: inv.pdf ---\nT", ["inv.pdf"])
    assert spec["content_text"].endswith("T") and spec["metadata_"] == {
        "attachments_done": True, "attachment_names": ["inv.pdf"]}


def _gmail_spec(body: str) -> dict:
    return {"source": "gmail", "source_event_id": "g:1", "occurred_at": AT, "metadata_": {},
            "content_text": f"Author: a@x [counterparty]\nSubject: Счёт\n---\n{body}"}


def _attachment_amounts(text: str) -> set[tuple[Decimal, str]]:
    return {(f.amount, f.currency) for f in extract_facts(text) if f.origin == "attachment"}


def test_writer_keeps_long_gmail_body_and_attachment():
    from base64 import urlsafe_b64encode

    from ingestor_gmail.message_parse import _format_event

    body = "я" * 200_000
    payload = {"mimeType": "text/plain", "body": {"data": urlsafe_b64encode(body.encode()).decode()}}
    spec = _format_event("test@example.invalid", {"id": "synthetic", "payload": payload})
    apply_blocks(spec, attachment_block("invoice.pdf", "Итого 5 EUR"), ["invoice.pdf"])
    text = event_values(spec)["content_text"]
    assert text.endswith("--- attachment: invoice.pdf ---\nИтого 5 EUR")
    assert text.split(ATTACHMENT_OPEN)[0].endswith("---\n" + body)
    assert _attachment_amounts(text) == {(Decimal("5.00"), "EUR")}


def test_writer_keeps_an_attachment_longer_than_the_body_ceiling():
    """Короткое тело и вложение длиннее 32 000: итог счёта в конце вложения не теряется."""
    spec = _gmail_spec("Счёт во вложении")
    long_pdf = "строка счёта\n" * 2_600 + "Total 2 300 грн"
    assert len(long_pdf) > 32_000
    apply_blocks(spec, attachment_block("invoice.pdf", long_pdf), ["invoice.pdf"])
    text = event_values(spec)["content_text"]
    assert text == spec["content_text"]
    assert _attachment_amounts(text) == {(Decimal("2300.00"), "UAH")}


def test_writer_keeps_the_attachment_when_the_body_has_a_marker_line():
    """Строка-маркер в теле письма: остаток тела не вытесняет настоящее вложение."""
    spec = _gmail_spec(("fwd\n--- attachment: x ---\n" + "я" * 32_000)[:32_000])
    apply_blocks(spec, attachment_block("invoice.pdf", "y" * 39_000 + " Total 2 300 грн"),
                 ["invoice.pdf"])
    text = event_values(spec)["content_text"]
    assert text == spec["content_text"]
    assert _attachment_amounts(text) == {(Decimal("2300.00"), "UAH")}


@pytest.mark.asyncio
async def test_all_gmail_attachments_survive(monkeypatch):
    from unittest.mock import AsyncMock

    data = b"x" * 80_000
    monkeypatch.setattr("ingestor_gmail.attachments.fetch_attachment", AsyncMock(return_value=data))
    parts = [{"filename": f"{i}.txt", "body": {"attachmentId": str(i)}} for i in range(7)]
    blocks, names = await attachment_blocks(None, "test", {"id": "test", "payload": {"parts": parts}})
    assert names == [f"{i}.txt" for i in range(7)]
    spec = _gmail_spec("body")
    apply_blocks(spec, blocks, names)
    assert event_values(spec)["content_text"].endswith(
        "".join(attachment_block(name, data.decode()) for name in names))


def test_all_pdf_pages_are_read():
    from io import BytesIO

    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    fonts = DictionaryObject({NameObject("/F1"): font})
    lines = [f"page-{i:03d}" for i in range(1, 101)]
    for line in lines:
        page = writer.add_blank_page(width=300, height=300)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 10 100 Td ({line}) Tj ET".encode())
        page[NameObject("/Contents")] = stream
    buf = BytesIO()
    writer.write(buf)
    assert attachment_text("test.pdf", "application/pdf", buf.getvalue()) == "\n".join(lines)


@pytest.mark.asyncio
async def test_save_facts_is_idempotent(sqlite_db):
    async with sqlite_db() as s:
        ev = EventRow(source="gmail", source_event_id="e1", content_text="x", occurred_at=AT)
        s.add(ev)
        await s.flush()
        facts = extract_facts("---\nОплата $10 и 20 EUR")
        assert await save_facts(s, ev.id, AT, facts) == 2
        assert await save_facts(s, ev.id, AT, facts) == 0
        await s.commit()
        assert (await s.execute(select(func.count()).select_from(EventMoneyRow))).scalar() == 2


def test_migration_098_shape():
    from pathlib import Path
    sql = (Path(__file__).resolve().parents[2] / "infra/migrations/098_event_money.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS event_money" in sql
    assert "CREATE INDEX IF NOT EXISTS ix_event_money_amount_time" in sql
    assert "uq_event_money" in sql and "ON DELETE CASCADE" in sql


def test_live_attachment_text_off_by_default_and_personal_only(monkeypatch):
    from ingestor_gmail.attachments import live_enabled
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","me@x"],["telegram","main"]]')
    monkeypatch.delenv("GMAIL_ATTACHMENT_TEXT", raising=False)
    assert not live_enabled("me@x")                      # режим выключен по умолчанию
    monkeypatch.setenv("GMAIL_ATTACHMENT_TEXT", "off")
    assert not live_enabled("me@x")
    monkeypatch.setenv("GMAIL_ATTACHMENT_TEXT", "on")
    assert live_enabled("me@x")                          # личный ящик из списка
    assert not live_enabled("work@corp.example")         # рабочий ящик — никогда
    monkeypatch.delenv("VERA_FINANCE_SOURCES")
    assert not live_enabled("me@x")                      # пустой список — никого


@pytest.mark.asyncio
async def test_poller_skips_attachments_for_non_allowed_account(monkeypatch):
    from types import SimpleNamespace

    from ingestor_gmail import mailbox_sync
    called = []

    async def boom(*a, **k):
        called.append(1)
        return "", []
    monkeypatch.setattr(mailbox_sync, "attachment_blocks", boom)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","me@x"]]')
    monkeypatch.setenv("GMAIL_ATTACHMENT_TEXT", "off")
    sync = mailbox_sync.Sync(account=SimpleNamespace(email="me@x"), token="t")
    spec = {"content_text": "x", "metadata_": {}}
    await sync.add_attachments({"id": "m"}, spec)
    assert not called and spec == {"content_text": "x", "metadata_": {}}


@pytest.mark.asyncio
async def test_saving_facts_writes_only_event_money(sqlite_db):
    """Парсинг фактов не создаёт проводок: затрагивается одна таблица event_money."""
    from vera_shared.db.engine import Base
    async with sqlite_db() as s:
        ev = EventRow(source="gmail", source_event_id="e2", content_text="x", occurred_at=AT)
        s.add(ev)
        await s.flush()
        before = {t: (await s.execute(select(func.count()).select_from(Base.metadata.tables[t]))).scalar()
                  for t in Base.metadata.tables if t.startswith("fin_")}
        await save_facts(s, ev.id, AT, extract_facts("---\n$5"))
        after = {t: (await s.execute(select(func.count()).select_from(Base.metadata.tables[t]))).scalar()
                 for t in before}
        assert before == after


@pytest.mark.asyncio
async def test_whatsapp_event_changed_after_select_is_not_downloaded(monkeypatch):
    """Статус сменился между отбором и чтением: ни скачивания, ни vision, ни записи."""
    from media_worker import whatsapp as wa

    row = {"id": 7, "source_event_id": "wa:" + "a" * 64, "account": "wa:" + "b" * 24,
           "occurred_at": AT, "metadata": {"media_kind": "image"}}
    batches = [[row], []]

    async def select(*a, **k):
        return batches.pop(0)

    async def not_eligible(event_id):
        return False

    calls = []

    async def fetch(*a):
        calls.append("fetch")
        return b"x"

    async def vision(*a):
        calls.append("vision")
        return "t"

    async def save(*a, **k):
        calls.append("save")

    monkeypatch.setattr(wa, "_select", select)
    monkeypatch.setattr(wa, "eligible", not_eligible)
    monkeypatch.setattr(wa, "_save", save)
    monkeypatch.setattr(wa, "_save_failed", save)
    report = await wa.run(True, images=True, vision=vision, fetch=fetch, pause=0)
    assert calls == [] and report.skipped_changed == 1 and report.recognized == 0


def test_whatsapp_writes_recheck_scope_and_images_need_flag(monkeypatch):
    import inspect

    from media_worker import whatsapp as wa

    for stmt in (wa._APPLY, wa._FAILED, wa._CHECK):
        sql = str(stmt)
        assert "source = 'whatsapp'" in sql and "project = 'personal'" in sql
        assert "account = ANY(:accounts)" in sql and "triage_status <> 'hidden'" in sql
    assert inspect.signature(wa.run).parameters["images"].default is False


@pytest.mark.asyncio
async def test_whatsapp_documents_only_without_vision_flag(monkeypatch):
    from media_worker import whatsapp as wa

    seen = {}

    async def select(after, start, limit, kinds):
        seen["kinds"] = kinds
        return []

    monkeypatch.setattr(wa, "_select", select)
    await wa.run(False)
    assert seen["kinds"] == ["document"]
    await wa.run(False, images=True)
    assert seen["kinds"] == ["document", "image"]


class _Res:
    rowcount = 1

    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _FakeDb:
    """get_session-замена: запоминает SQL и отдаёт заранее заданные строки."""

    def __init__(self, rows=()):
        self.rows, self.sql, self.params = list(rows), [], []
        self.commits = 0

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, stmt, params=None):
        self.sql.append(str(stmt))
        self.params.append(params)
        return _Res(self.rows)

    async def commit(self):
        self.commits += 1


def _wa_row(kind="image", event_id=7):
    return {"id": event_id, "source_event_id": "wa:" + "a" * 64, "account": "wa:" + "b" * 24,
            "occurred_at": AT, "metadata": {"media_kind": kind, "media_meta": {"name": "c.txt", "mime": "text/plain"}}}


async def _run_wa(monkeypatch, wa, *, eligible_seq, fetch, vision, images=True):
    rows = [[_wa_row()], []]
    seq = list(eligible_seq)

    async def select(*a, **k):
        return rows.pop(0)

    async def eligible(event_id):
        return seq.pop(0)

    saved = []

    async def save(row, block, report):
        saved.append(block)

    async def save_failed(row, reason):
        saved.append(("failed", reason))

    monkeypatch.setattr(wa, "_select", select)
    monkeypatch.setattr(wa, "eligible", eligible)
    monkeypatch.setattr(wa, "_save", save)
    monkeypatch.setattr(wa, "_save_failed", save_failed)
    report = await wa.run(True, images=images, vision=vision, fetch=fetch, pause=0)
    return report, saved


@pytest.mark.asyncio
async def test_whatsapp_hidden_during_download_provider_not_called(monkeypatch):
    from media_worker import whatsapp as wa
    calls = []

    async def fetch(*a):
        return b"img"

    async def vision(*a):
        calls.append("provider")
        return "t"

    # допущено перед скачиванием, скрыто к моменту передачи картинки
    report, saved = await _run_wa(monkeypatch, wa, eligible_seq=[True, False], fetch=fetch, vision=vision)
    assert calls == [] and saved == [] and report.skipped_changed == 1


@pytest.mark.asyncio
async def test_whatsapp_image_sent_when_still_eligible_and_results_saved(monkeypatch):
    from media_worker import whatsapp as wa

    async def fetch(*a):
        return b"img"

    async def vision(b64, mime):
        return "Чек 100 USD"

    report, saved = await _run_wa(monkeypatch, wa, eligible_seq=[True, True], fetch=fetch, vision=vision)
    assert saved == ["\n--- recognized photo ---\nЧек 100 USD"] and report.recognized == 1


@pytest.mark.asyncio
async def test_whatsapp_download_failure_marks_unavailable_and_vision_error_leaves_unmarked(monkeypatch):
    from media_worker import whatsapp as wa

    async def bad_fetch(*a):
        raise ValueError("expired")

    async def vision(*a):
        raise RuntimeError("broker down")

    report, saved = await _run_wa(monkeypatch, wa, eligible_seq=[True], fetch=bad_fetch, vision=vision)
    assert saved == [("failed", "expired")] and report.skipped_download == 1

    async def fetch(*a):
        return b"img"

    report, saved = await _run_wa(monkeypatch, wa, eligible_seq=[True, True], fetch=fetch, vision=vision)
    assert saved == [] and report.failed == 1


@pytest.mark.asyncio
async def test_whatsapp_read_media_document_and_download_guards():
    from media_worker import whatsapp as wa
    row = _wa_row("document")
    block = await wa.read_media(row, "Итого 5 EUR".encode(), None)
    assert block == "\n--- attachment: c.txt ---\nИтого 5 EUR"
    assert await wa.read_media({**row, "metadata": {"media_kind": "document", "media_meta": {"name": "x.zip"}}},
                               b"PK", None) is None
    with pytest.raises(ValueError):
        await wa.download("bad", "wa:" + "b" * 24, socket="/x")


@pytest.mark.asyncio
async def test_whatsapp_db_helpers_use_scope_and_commit(monkeypatch):
    from media_worker import whatsapp as wa
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["whatsapp","wa:' + "b" * 24 + '"]]')
    db = _FakeDb(rows=[(1,)])
    monkeypatch.setattr(wa, "get_session", db)
    assert await wa.eligible(7) is True
    assert db.params[-1]["accounts"] == ["wa:" + "b" * 24]
    report = wa.Report(apply=True)
    db.rows = [("\n--- attachment: a ---\n$5",)]
    await wa._save(_wa_row(), "\n--- attachment: a ---\n$5", report)
    assert db.commits == 1 and report.facts_added == 1
    await wa._save_failed(_wa_row(), "gone")
    assert db.commits == 2
    db.rows = [{"id": 1}]
    assert await wa._select(0, AT, 10, ["document"]) == [{"id": 1}]
    monkeypatch.delenv("VERA_FINANCE_SOURCES")
    assert await wa._select(0, AT, 10, ["document"]) == []


def test_wa_media_run_module_imports():
    from media_worker import wa_media_run
    assert callable(wa_media_run._main)

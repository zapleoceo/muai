"""The owner's private triage context lives in the database: with the same values the prompt does not change.

All values here are invented: the real ones exist only in the database.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType

import pytest
from brain_triage import owner_context, prompts, triage_calls
from brain_triage.owner_context import OwnerContext
from sqlalchemy import select
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.llm import untrusted_block

VERA3 = Path(__file__).resolve().parents[2]
SEED = VERA3 / "scripts" / "seed_triage_owner_context.py"
OWNER = OwnerContext(context="Контекст: супруга Аглая и сын Евсей (family), начальник П. Синицын (p@example.org).",
                     family="Аглая/Евсей/родители")
BODY = {"context": OWNER.context, "family": OWNER.family}
BULK = {"bulk": ["precedence"]}


@pytest.fixture(autouse=True)
def _real_reading(monkeypatch):
    monkeypatch.setattr(triage_calls, "load_owner_context", owner_context.load_owner_context)
    monkeypatch.setattr(owner_context, "_told", set())
    monkeypatch.setattr(owner_context, "_due", {})


def _row(ident: int = 1, source: str = "gmail", metadata: dict | None = None) -> EventRow:
    return EventRow(id=ident, source=source, account="box", content_text="Письмо {n}: family — семья/родители;",
                    occurred_at=datetime(2026, 12, 25), metadata_=metadata or {})


def _module_with(owner: OwnerContext) -> ModuleType:
    """prompts.py as it was before the move: the values stand in the constants themselves."""
    source = Path(prompts.__file__).read_text(encoding="utf-8")
    for name, value in (("_FAMILY_RULE", f"family — {owner.family};"), ("_TRIAGE_CONTEXT", owner.context)):
        source, count = re.subn(rf"^{name} = (\(\n.*?\n\)|[^\n]*)$", lambda _, n=name, v=value: f"{n} = {v!r}",
                                source, flags=re.M | re.S)
        assert count == 1, name
    module = ModuleType("prompts_before")
    exec(compile(source, "prompts_before.py", "exec"), module.__dict__)
    return module


@pytest.mark.parametrize("owner", [
    OWNER,
    OwnerContext(context="{n} {} }{ {{x}} %s \\1 \"кавычки\"\n$", family="{source}/{0}/\\g<0>"),
    OwnerContext(context="family — семья/родители;", family=prompts._TRIAGE_CONTEXT),
])
def test_values_give_the_same_bytes_as_the_constants_did(monkeypatch, owner):
    monkeypatch.setattr(untrusted_block, "untrusted_tag", lambda kind: f"UNTRUSTED_{kind}_0")
    before = _module_with(owner)
    for source in ("gmail", "voice", "telegram"):
        row = _row(source=source)
        assert prompts.build_single_prompt(row, owner) == before.build_single_prompt(row)
        assert prompts.build_single_prompt(row, owner) != prompts.build_single_prompt(row)
    # The batch constants went through .format(), so there braces had to be doubled by hand.
    batch = _module_with(OwnerContext(*(v.replace("{", "{{").replace("}", "}}") for v in (owner.context, owner.family))))
    for rows in ([_row(1), _row(2)], [_row(1, metadata=BULK), _row(2, metadata=BULK)]):
        assert prompts.build_batch_prompt(rows, owner) == batch.build_batch_prompt(rows)


async def _put(body: object) -> None:
    async with owner_context.get_session() as s:
        s.add(ConsoleStudioItemRow(kind=owner_context.KEY[0], id=owner_context.KEY[1], body=body))


async def _alerts() -> list[RoomMessageRow]:
    async with owner_context.get_session() as s:
        return list((await s.execute(select(RoomMessageRow).order_by(RoomMessageRow.to_agent))).scalars())


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_a_good_record_is_used_without_an_alert():
    await _put(BODY)
    assert await owner_context.load_owner_context() == OWNER
    assert await _alerts() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
@pytest.mark.parametrize(("body", "word"), [
    (None, "missing"), ("Аглая", "broken"), ({}, "broken"), ({"context": OWNER.context}, "broken"),
    ({"context": " ", "family": "x"}, "broken"), ({"context": OWNER.context, "family": 1}, "broken"),
])
async def test_without_a_good_record_triage_goes_on_and_agents_are_told_once(monkeypatch, body, word):
    if body is not None:
        await _put(body)
    sent = []

    async def chat(*, messages, **_):
        sent.append(messages[0]["content"])
        return '{"importance": 10, "project": "other"}', {}

    async def capability():
        return "chat:fast"

    monkeypatch.setattr(triage_calls, "chat_async", chat)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", capability)
    for _replica in range(2):
        owner_context._told.clear()
        for _event in range(2):
            assert (await triage_calls.triage_one(_row()))["importance"] == 10
    assert sent == [prompts.TRIAGE_PROMPT_TEMPLATE] * 4
    alerts = await _alerts()
    assert [a.to_agent for a in alerts] == ["claude-duet", "dot"]
    assert all(word in a.message_id and "Аглая" not in a.body for a in alerts)


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_an_undelivered_alert_does_not_stop_triage_and_is_tried_again(monkeypatch):
    results = iter([False, True, True, True])
    calls = []

    async def post(message_id, *_args, **_kwargs):
        calls.append(message_id)
        return next(results)

    monkeypatch.setattr(owner_context, "post_alert", post)
    for _ in range(3):
        assert await owner_context.load_owner_context() is None
    assert len(calls) == 3   # one failed, then both recipients


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_a_database_error_costs_no_attempt_and_is_told_once_the_database_is_back(monkeypatch):
    await _put(BODY)
    sent = []

    async def chat(*, messages, **_):
        sent.append(messages[0]["content"])
        return '{"importance": 10, "project": "other"}', {}

    async def capability():
        return "chat:fast"

    def down():
        raise OSError("connection refused")

    async def undelivered(*_args, **_kwargs):
        return False

    monkeypatch.setattr(triage_calls, "chat_async", chat)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", capability)
    with monkeypatch.context() as broken:
        broken.setattr(owner_context, "get_session", down)
        broken.setattr(owner_context, "post_alert", undelivered)
        for _ in range(2):
            assert (await triage_calls.triage_one(_row()))["importance"] == 10
    assert sent == [prompts.TRIAGE_PROMPT_TEMPLATE] * 2
    for _ in range(2):
        assert await owner_context.load_owner_context() == OWNER
    alerts = await _alerts()
    assert [a.to_agent for a in alerts] == ["claude-duet", "dot"]
    assert all("unreadable" in a.message_id for a in alerts)


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_both_calls_send_the_values_from_the_database(monkeypatch):
    await _put(BODY)
    sent = []

    async def chat(*, messages, **_):
        sent.append(messages[0]["content"])
        raise RuntimeError("stop")

    async def capability():
        return "chat:fast"

    monkeypatch.setattr(triage_calls, "chat_async", chat)
    monkeypatch.setattr(triage_calls, "resolve_triage_capability", capability)
    with pytest.raises(RuntimeError):
        await triage_calls.triage_one(_row())
    with pytest.raises(RuntimeError):
        await triage_calls.triage_group_batch([_row(1), _row(2)])
    assert len(sent) == 2 and all(OWNER.context in s and f"family — {OWNER.family};" in s for s in sent)


# ─── the release script, run the way the instruction runs it: through stdin, against the old code ───

def _old_image(tmp_path: Path, *, new_code: bool = False) -> Path:
    package = tmp_path / "image" / "brain_triage"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "prompts.py").write_text(
        f"_TRIAGE_CONTEXT = {OWNER.context!r}\n"
        f"_TRIAGE_RULES = {'Правила: news — новости; family — ' + OWNER.family + '; other — прочее.'!r}\n",
        encoding="utf-8")
    if new_code:
        (package / "owner_context.py").write_text("", encoding="utf-8")
    return package.parent


def _seed(tmp_path: Path, image: Path) -> tuple[int, str]:
    path = os.pathsep.join([str(image), str(VERA3 / "shared"), os.environ.get("PYTHONPATH", "")])
    env = {**os.environ, "PYTHONPATH": path, "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"}
    done = subprocess.run([sys.executable, "-"], input=SEED.read_bytes(), capture_output=True, env=env,
                          cwd=tmp_path, timeout=60, check=False)
    output = (done.stdout + done.stderr).decode("utf-8", "replace")
    assert "Аглая" not in output and "Traceback" not in output
    return done.returncode, output


async def _stored() -> object:
    async with owner_context.get_session() as s:
        row = await s.get(ConsoleStudioItemRow, owner_context.KEY)
        return row.body if row else None


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_the_script_moves_the_values_out_of_the_old_code_and_repeats_safely(tmp_path):
    image = _old_image(tmp_path)
    code, output = _seed(tmp_path, image)
    assert (code, output.strip()) == (0, "OK: written and confirmed")
    assert await owner_context.load_owner_context() == OWNER
    code, output = _seed(tmp_path, image)
    assert code == 0 and "already" in output


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_the_script_writes_nothing_when_it_cannot_confirm(tmp_path):
    code, output = _seed(tmp_path, _old_image(tmp_path, new_code=True))
    assert code == 1 and "NOTHING WRITTEN" in output and await _stored() is None
    (tmp_path / "image" / "brain_triage" / "owner_context.py").unlink()
    await _put({"context": "other", "family": "other"})
    code, output = _seed(tmp_path, tmp_path / "image")
    assert code == 1 and "NOTHING WRITTEN" in output
    assert await _stored() == {"context": "other", "family": "other"}


def test_a_database_error_is_reported_without_the_values(tmp_path):
    code, output = _seed(tmp_path, _old_image(tmp_path))   # the file has no tables
    assert code == 1 and output.startswith("NOT CONFIRMED: OperationalError")

"""Агент-диспетчер решает по контексту: проверяем, что он видит, и как исполняется его решение."""
import json
from datetime import timedelta

import pytest
from dashboard.console.inbox import (
    context,
    dispatch,
    feed,
    jobs,
    markers,
    rapid,
    repo,
    worker,
)
from dashboard.console.studio_team import state as st
from ingestor_gmail.message_parse import bulk_markers
from sqlalchemy import select
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.timeutil import utc_naive_now

# Путь отката: пакетный разбор worker.tick и модель dispatch.decide (INBOX_TRIAGE=legacy).
pytestmark = [pytest.mark.asyncio, pytest.mark.inbox_legacy]

HEAD = "Author: @Dimondra_Ai_Bot [counterparty]\nFrom: My_Ai (@Dimondra_Ai_Bot)\nChat: My_Ai (user)\nDirection: received\n---\n"
CLOSURE = HEAD + ("✅ Разработка · Telegram · №100\n\nРезультат проверен.\n\n"
                  "Подробности в карточке\nhttps://my.zapleo.com/#task:main:vera-inbox-100")
ASUS = ("Ваш RMA-номер: RMA 77812. Устройство получено сервисным центром.\n\n"
        "On Mon, 1 Dec 2026 ASUS Support <rma@asus.example> wrote:\n> Заказ №5501 на 990 usd оформлен\n")


def event(n, text, *, source="telegram", at=None, **meta):
    return EventRow(id=n, source=source, source_event_id=str(n), content_text=text, account="a",
                    project="personal",
                    occurred_at=at or utc_naive_now(), metadata_=meta, triage_status="done", importance=50,
                    triage_metadata={"needs_action": False})


async def add(db, *rows):
    async with db() as s:
        s.add_all(rows)


def card_from(chat, key="vera-inbox-100", source=50):
    """Открытая карточка, заведённая по более раннему сообщению диалога chat."""
    return [RoomTaskRow(room="main", task_id=key, status="open", created_by="t", title="x",
                        refs=[{"kind": "event", "ref": str(source)}]),
            event(source, "Исходное поручение", chat_id=chat, chat_type="user", at=utc_naive_now() - timedelta(hours=1))]


def agent(answer, seen=None):
    async def ask(**kw):
        inputs = json.loads(kw["messages"][1]["content"])["inputs"]
        if seen is not None:
            seen.update({r["id"]: r for r in inputs})
        return json.dumps({"items": [{"confidence": 0.97, "id": r["id"], **answer(r)} for r in inputs]}), {}
    return ask


async def test_quote_refs_and_bulk_markers():
    text, quoted = markers.split_quote(ASUS)
    assert quoted and "5501" not in text and markers.refs(text) == ["rma 77812"]
    assert markers.split_quote("Заказ №9 оплачен 10 €\n> старое") == ("Заказ №9 оплачен 10 €", True)
    assert markers.split_quote("Без цитаты") == ("Без цитаты", False)
    assert markers.refs("Счёт №14 на 1 200 ₽") == ["14", "1200 rub"]
    assert bulk_markers({"list-unsubscribe": "<mailto:x>"}, []) == ["list-unsubscribe"]
    assert bulk_markers({}, ["INBOX", "CATEGORY_PROMOTIONS"]) == ["category_promotions"]
    assert bulk_markers({"from": "no-reply@bank.example"}, ["CATEGORY_UPDATES"]) == []


async def test_context_flags_own_bot_bulk_and_new_text(sqlite_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "85:secret")
    await add(sqlite_db, event(1, CLOSURE, chat_id=85, chat_type="user", sender_id=85),
              event(2, HEAD + "Вопрос по задаче", chat_id=85, chat_type="user", sender_username="alice"),
              event(3, "---\n" + ASUS, source="gmail", thread_id="t1", subject="RMA", bulk=["list-id"]))
    packet, _ = await context.packet(await repo.events())
    rows = {r["id"]: r for r in packet["inputs"]}
    assert rows[1]["note"].endswith("о карточке vera-inbox-100")
    assert "note" not in rows[2]
    assert rows[3]["bulk"] == ["list-id"] and rows[3]["quoted"] and rows[3]["refs"] == ["rma 77812"]
    assert "5501" not in rows[3]["excerpt"]


def _report():
    return "✅ План проверен\n\nКарточка задачи https://my.zapleo.com/#task:main:demo"


def _draft(title="Срочное личное сообщение"):
    return f"{title}\nОт кого — Тест\n\nВариант ответа\nСпасибо.\nСобеседнику ничего не отправлено."


@pytest.mark.parametrize("fast", [True, False])
async def test_no_echo_but_same_chat_request_reaches_office(sqlite_db, monkeypatch, fast):
    monkeypatch.setenv("OWN_BOT_IDS", "85")
    cfg = await worker.configure(True)
    meta = {"chat_id": 85, "chat_kind": "private", "direction": "received", "author_role": "counterparty"}
    await add(sqlite_db,
              event(1, HEAD + "[messagemediawebpage] " + _report(), **meta, sender_id=85),
              event(2, HEAD + _draft(), **meta, sender_id=85),
              event(3, "Проверь план на завтра", **meta, sender_id=86))
    seen = []

    async def assign(rows, *args, **kwargs):
        seen.extend(r["id"] for r in rows)
        return {r["id"]: {"route": "ops"} for r in rows}

    monkeypatch.setattr(dispatch, "decide", assign)
    if fast:
        await st.put("inbox", "config", {**cfg, "fast_dispatch": True})
        for ident in ("1", "2", "3"):
            ticket = await st.put(jobs.INPUT, ident, {"fence": "test"})
            await rapid.process_event(ticket)
    await worker.tick()
    await worker.tick()
    assert seen == [3]
    receipts = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    for ident in ("1", "2"):
        assert receipts[ident]["decision"] == "memory"
        assert not receipts[ident]["task_id"]
    assert receipts["3"]["task_id"] == "vera-inbox-3"
    async with sqlite_db() as db:
        assert list(await db.scalars(select(RoomTaskRow.task_id))) == ["vera-inbox-3"]
    assert {item["id"] for item in (await feed.inbox("", "", "", ""))["items"]} == {"1", "2", "3"}


async def test_own_service_notice_requires_sender_and_complete_template(monkeypatch):
    monkeypatch.setenv("OWN_BOT_USERNAMES", "demo_notice_bot")
    meta = {"sender_username": "@Demo_Notice_Bot", "chat_id": 85}
    plain = ("✅ Тест · Карточка https://my.zapleo.com/#task:main:demo\n\nВсё готово.\n\n"
             "Исполнитель — Тест\nВремя начала не записано\nНет данных об учтённых затратах по задаче.")
    linked = ("✅ Тест · №10\n\nВсё готово.\n\nИсполнитель — Тест\nНачало работы — 10:00\n"
              "До закрытия прошло 00:01:00\nЗатраты по отчёту исполнителя — 1 USD")
    for body in ("✅ План проверен\n\n№64677", "✅ План проверен\n\n№64677 · Исходное сообщение",
                 "Вопрос Офиса №3 · Календарь\n\nВыбрать дату?\n\n№123",
                 _report(), "✅ План проверен\n\nКарточка задачи · Исходное сообщение", plain, linked, _draft(), _draft("Ответ на твой вопрос")):
        row = {"source": "telegram", "content": body, "meta": meta}
        assert markers.own_service_notice(row)
        assert not markers.own_service_notice({**row, "source": "gmail"})
        assert not markers.own_service_notice({**row, "meta": {"chat_id": 85, "sender_id": 86}})
        assert not markers.own_service_notice({**row, "meta": {**meta, "direction": "sent"}})
        assert not markers.own_service_notice({**row, "content": body + "\nПроверь это заново"})
    for text in ("Срочное личное сообщение", "Проверь план", CLOSURE):
        assert not markers.own_service_notice({"source": "telegram", "content": text, "meta": meta})


WAITING = ("[messagemediawebpage] Никто не берёт задачи Офиса: 2\n\n• Финансы: подключить кошелёк (ждёт 7 ч)\n\n"
           "Что можно сделать: откройте Claude или Codex и подключите к Офису.")


@pytest.mark.parametrize("fast", [False, True])
async def test_only_the_sender_id_of_our_bot_closes_a_message_without_a_card(sqlite_db, monkeypatch, fast):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "200:test")
    cfg = await worker.configure(True)
    meta = {"chat_id": 200, "chat_kind": "private", "direction": "received", "author_role": "counterparty"}
    await add(sqlite_db,
              event(1, HEAD + WAITING, **meta, sender_id=200, nature="my_intent"),
              event(2, HEAD + WAITING, **{**meta, "direction": "sent", "author_role": "self"}, sender_id=7),
              event(3, HEAD + WAITING, **{**meta, "chat_id": 201}, sender_id=201))
    seen = []

    async def assign(rows, *args, **kwargs):
        seen.extend(r["id"] for r in rows)
        return {r["id"]: {"route": "ops"} for r in rows}

    monkeypatch.setattr(dispatch, "decide", assign)
    if fast:
        await st.put("inbox", "config", {**cfg, "fast_dispatch": True})
        for ident in ("1", "2", "3"):
            await rapid.process_event(await st.put(jobs.INPUT, ident, {"fence": "test"}))
    await worker.tick()
    await worker.tick()
    receipts = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    assert receipts["1"]["decision"] == "memory" and not receipts["1"]["task_id"]
    assert 1 not in seen and 3 in seen
    assert receipts["3"]["task_id"] == "vera-inbox-3"


def test_the_owner_writing_to_our_bot_is_not_a_notice(monkeypatch):
    monkeypatch.setenv("OWN_BOT_IDS", "200")
    meta = {"sender_id": 200, "chat_id": 200, "chat_kind": "private", "direction": "received"}
    row = {"source": "telegram", "content": WAITING, "meta": meta}
    assert markers.own_service_notice(row)
    for missing in ("direction", "chat_kind", "chat_id"):  # неполная запись ничего не доказывает
        assert not markers.own_service_notice({**row, "meta": {k: v for k, v in meta.items() if k != missing}})
    for override in ({"sender_id": 7, "direction": "sent"}, {"author_role": "self"}, {"from_me": True},
                     {"sender_id": 201, "chat_id": 201}, {"chat_kind": "group"}, {"chat_id": -100200}):
        assert not markers.own_service_notice({**row, "meta": {**meta, **override}})


async def test_candidates_by_thread_and_ref_are_hints(sqlite_db):
    old = utc_naive_now() - timedelta(hours=2)
    await add(sqlite_db, event(10, "---\nRMA 77812 принят", source="gmail", thread_id="t1", subject="RMA", at=old),
              event(11, "---\nЗаказ №1 оформлен", source="gmail", thread_id="t1", subject="RMA", at=old),
              event(12, "---\n" + ASUS, source="gmail", thread_id="t1", subject="RMA"),
              *(RoomTaskRow(room="main", task_id=key, status="open", created_by="test", title=key,
                            last_progress_text="ждём сервис", refs=[{"kind": "event", "ref": ref}])
                for key, ref in (("vera-inbox-10", "10"), ("vera-inbox-11", "11"))))
    packet, _ = await context.packet([r for r in await repo.events() if r["id"] == 12])
    hints = {c["card"]: c for c in packet["inputs"][0]["candidates"]}
    assert hints["vera-inbox-10"]["why"] == "тот же диалог, совпадает rma 77812"
    assert hints["vera-inbox-10"]["last"] == "ждём сервис"
    assert hints["vera-inbox-11"]["why"] == "тот же диалог"


async def test_agent_actions_are_applied_without_closing_cards(sqlite_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "85:secret")
    await worker.configure(True)
    await add(sqlite_db, *card_from(7),
              event(1, CLOSURE, chat_id=85, chat_type="user", sender_id=85),
              event(2, "Посылка доставлена", chat_id=7, chat_type="user"),
              event(3, "Сделай отчёт по продажам", chat_id=8, chat_type="user"),
              event(4, "Это про что?", chat_id=9, chat_type="user"),
              event(5, "Продолжение", chat_id=6, chat_type="user"),
              event(6, "Когда встреча?", chat_id=10, chat_type="user"))
    plan = {1: {"action": "noise", "reason": "наш отчёт о закрытии карточки"},
            2: {"action": "fact_to_card", "card": "vera-inbox-100", "reason": "посылка по карточке"},
            3: {"action": "new_task", "route": "research", "brief": "Подготовить отчёт по продажам",
                "reason": "прямое поручение"},
            4: {"action": "ask_owner", "question": "Это новая задача?"},
            5: {"action": "fact_to_card", "card": "missing", "reason": "?"},
            6: {"action": "new_task", "route": "ops", "needs_executor": False, "result": "Встреча в среду"}}
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: plan[r["id"]]))
    await worker.tick()
    got = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    assert got["1"]["decision"] == "noise" and "закрытии" in got["1"]["reason"]
    assert got["2"]["task_id"] == "vera-inbox-100" and "посылка по карточке" in got["2"]["reason"]
    assert got["3"]["task_id"] == "vera-inbox-3" and "прямое поручение" in got["3"]["reason"]
    assert got["4"]["review"] and got["4"]["reason"] == "Вопрос владельцу · Это новая задача?"
    assert got["5"]["review"] and not got["5"]["task_id"]
    assert got["6"]["decision"] == "memory" and got["6"]["reason"] == "Агент: Встреча в среду"
    assert not got["6"]["task_id"]
    async with sqlite_db() as db:
        card = await db.get(RoomTaskRow, ("main", "vera-inbox-100"))
        assert card.status == "open"
        [fact] = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == "vera-inbox-100")))
        assert fact.status == "info" and "event:2" in fact.body


async def test_follow_up_of_a_finished_input_is_not_a_question(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, event(1, "Когда встреча?", chat_id=10, chat_type="user"),
              event(2, "И где?", chat_id=10, chat_type="user"))
    plan = {1: {"action": "new_task", "route": "reply", "needs_executor": False, "result": "Черновик: в среду"},
            2: {"action": "fact_to_card", "card": 1, "reason": "продолжение вопроса"}}
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: plan[r["id"]]))
    await worker.tick()
    got = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    assert got["1"]["dispatcher_reaction"] == "reply_needed" and "в среду" in got["1"]["reason"]
    assert got["2"]["decision"] == "memory" and not got["2"].get("review") and not got["2"]["task_id"]


async def test_model_failure_keeps_items_visible_as_pending(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, event(1, "Привет", chat_id=7, chat_type="user"))

    async def broken(**kw):
        raise ConnectionError("broker down")

    async def visible_pending():
        [item] = (await feed.inbox("", "pending", "", ""))["items"]
        assert item["id"] == "1" and "недоступен" in item["reason"]

    monkeypatch.setattr(dispatch, "chat_async", broken)
    for _ in range(2):
        assert await worker.tick() == 60
        await visible_pending()
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: {"action": "made_up"}))
    assert await worker.tick() == 60
    await visible_pending()
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: {"action": "memory", "reason": "приветствие"}))
    await worker.tick()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"


async def test_listener_recording_is_context_and_voice_command_is_order(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, event(1, "Обсуждали, что надо бы переделать лендинг", source="voice", session_id="s1"),
              event(2, "Вера, мне нужна помощь. Переделай лендинг", source="voice_command", session_id="c1"))
    seen = {}

    def answer(row):
        if "контекст" in row["note"]:
            return {"action": "memory", "reason": "запись обсуждения, не поручение"}
        return {"action": "new_task", "route": "tech", "brief": "Переделать лендинг", "reason": "поручение"}

    monkeypatch.setattr(dispatch, "chat_async", agent(answer, seen))
    await worker.tick()
    assert "слушателя" in seen[1]["note"] and "кодовой фразой" in seen[2]["note"]
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "memory"
    assert (await st.find(repo.RECEIPT, "2"))["task_id"] == "vera-inbox-2"


async def test_comparative_run(sqlite_db, monkeypatch):
    """Три типичных входящих: что видит агент и что он выбрал (LLM подменён правилом по контексту)."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "85:secret")
    await worker.configure(True)
    old = utc_naive_now() - timedelta(hours=1)
    await add(sqlite_db, RoomTaskRow(room="main", task_id="vera-inbox-100", status="open", created_by="t",
                                     title="Сверить счёт поставщика", refs=[{"kind": "event", "ref": "20"}]),
              event(20, "Пришлите, пожалуйста, счёт №14", chat_id=7, chat_type="user", at=old),
              event(1, CLOSURE, chat_id=85, chat_type="user", sender_id=85),
              event(2, "Счёт №14 отправил, оплатим завтра", chat_id=7, chat_type="user"),
              event(3, "Дима, подготовь, пожалуйста, договор аренды", chat_id=9, chat_type="user"))
    seen = {}

    def answer(row):
        if row.get("note", "").startswith("отправитель — наш бот"):
            return {"action": "noise", "reason": "наше уведомление о карточке, не поручение"}
        if row.get("candidates"):
            return {"action": "fact_to_card", "card": row["candidates"][0]["card"], "reason": "статус по карточке"}
        return {"action": "new_task", "route": "reply", "brief": "Подготовить договор аренды", "reason": "прямое поручение"}

    monkeypatch.setattr(dispatch, "chat_async", agent(answer, seen))
    await worker.tick()
    got = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    lines = ["| № | Входящее | Контекст агенту | Действие | Итог |", "|---|---|---|---|---|"]
    for n, label in ((1, "дубль нашего отчёта о закрытии"), (2, "статус по существующей карточке"),
                     (3, "обычное прямое поручение")):
        hint = {k: seen[n][k] for k in ("note", "refs", "candidates") if k in seen[n]}
        lines.append(f"| {n} | {label} | `{json.dumps(hint, ensure_ascii=False)}` | {answer(seen[n])['action']} | "
                     f"{got[str(n)]['decision']} · {got[str(n)].get('task_id') or '—'} |")
    print("\n" + "\n".join(lines))  # видно с pytest -s: таблица для сравнения в PR
    assert [got[str(n)]["decision"] for n in (1, 2, 3)] == ["noise", "action", "action"]
    assert got["2"]["task_id"] == "vera-inbox-100" and got["3"]["task_id"] == "vera-inbox-3"


RAW = ("пишите ivan.petrov@example.com, +7 916 123-45-67, IBAN DE89370400440532013000, "
       "оплата по QR https://pay.example/qr?id=9", "Полный текст письма: «Переведите 50 000 руб на карту 4111 1111 1111 1111»")


async def test_model_reason_with_contacts_never_reaches_the_card(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, *card_from(7),
              event(1, "Счёт оплачен", chat_id=7, chat_type="user"),
              event(2, "Нужно оплатить поставщику", chat_id=8, chat_type="user"))
    plan = {1: {"action": "fact_to_card", "card": "vera-inbox-100", "reason": RAW[0]},
            2: {"action": "new_task", "route": "finance", "brief": RAW[1], "reason": RAW[0] + RAW[1]}}
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: plan[r["id"]]))
    await worker.tick()
    async with sqlite_db() as db:
        cards = [" ".join(filter(None, (t.title, t.next_action, t.note)))
                 for t in await db.scalars(select(RoomTaskRow))]
        posts = [m.body for m in await db.scalars(select(RoomMessageRow))]
    assert len(cards) == 2 and posts
    shared = " ".join(cards + posts)
    for leak in ("ivan.petrov", "916", "DE89", "pay.example", "4111", "50 000", "Переведите"):
        assert leak not in shared, leak
    assert (await st.find(repo.RECEIPT, "1"))["task_id"] == "vera-inbox-100"
    assert (await st.find(repo.RECEIPT, "2"))["task_id"] == "vera-inbox-2"


async def test_partial_batch_failure_keeps_done_items_and_comment_once(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, *card_from(7),
              event(1, "Посылка доставлена", chat_id=7, chat_type="user"),
              event(2, "Сделай отчёт", chat_id=8, chat_type="user"))
    plan = {1: {"action": "fact_to_card", "card": "vera-inbox-100", "reason": "доставка"},
            2: {"action": "new_task", "route": "research", "brief": "Подготовить отчёт"}}
    asked = {}
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: plan[r["id"]], asked))
    real = dispatch.enqueue

    async def broken(*a, **k):
        raise RuntimeError("room unavailable")

    monkeypatch.setattr(dispatch, "enqueue", broken)
    assert await worker.tick() == 60
    first = await st.find(repo.RECEIPT, "1")
    assert first["decision"] == "action" and first["task_id"] == "vera-inbox-100"
    assert (await st.find(repo.RECEIPT, "2"))["decision"] == "pending"
    monkeypatch.setattr(dispatch, "enqueue", real)
    asked.clear()
    await worker.tick()
    assert set(asked) == {2}
    assert await st.find(repo.RECEIPT, "1") == first
    assert (await st.find(repo.RECEIPT, "2"))["task_id"] == "vera-inbox-2"
    await dispatch.attach(1, "vera-inbox-100", "повтор")
    async with sqlite_db() as db:
        posts = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == "vera-inbox-100")))
    assert len(posts) == 1


async def test_fact_target_must_come_from_the_items_own_context(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, *card_from(7), event(1, "Посылка доставлена", chat_id=7, chat_type="user"),
              event(2, "Совсем другой разговор", chat_id=9, chat_type="user"))
    seen = {}
    # Модель ошибочно относит B (другой диалог) к карточке A и подсовывает linked/same напрямую.
    plan = {1: {"action": "fact_to_card", "card": "vera-inbox-100"},
            2: {"action": "fact_to_card", "card": "vera-inbox-100", "linked": "vera-inbox-100", "same": 1}}
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: plan[r["id"]], seen))
    await worker.tick()
    assert seen[1]["dialog"] != seen[2]["dialog"] and "candidates" not in seen[2]
    assert (await st.find(repo.RECEIPT, "1"))["task_id"] == "vera-inbox-100"
    other = await st.find(repo.RECEIPT, "2")
    assert other["review"] and not other["task_id"] and "вне контекста" in other["reason"]
    async with sqlite_db() as db:
        posts = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == "vera-inbox-100")))
    assert [p.body.rsplit(":", 1)[-1] for p in posts] == ["1"]


async def test_batch_reference_only_within_the_same_dialog(sqlite_db, monkeypatch):
    await worker.configure(True)
    at = utc_naive_now()
    await add(sqlite_db, event(1, "Сделай отчёт", chat_id=7, chat_type="user", at=at + timedelta(seconds=1)),
              event(2, "И добавь графики", chat_id=7, chat_type="user", at=at + timedelta(seconds=2)),
              event(3, "Купи билеты", chat_id=9, chat_type="user", at=at + timedelta(seconds=3)))
    plan = {1: {"action": "new_task", "route": "research", "brief": "Подготовить отчёт"},
            2: {"action": "fact_to_card", "card": 1}, 3: {"action": "fact_to_card", "card": 1}}
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: plan[r["id"]]))
    await worker.tick()
    got = {n: await st.find(repo.RECEIPT, str(n)) for n in (1, 2, 3)}
    assert got[1]["task_id"] == got[2]["task_id"] == "vera-inbox-1"
    assert got[3]["review"] and not got[3]["task_id"]


async def test_owner_rules_reach_agent_and_work_message_makes_no_card(sqlite_db, monkeypatch):
    await worker.configure(True)
    await add(sqlite_db, event(1, "Коллеги из школы просят поправить сборку релиза до пятницы (рабочий чат команды)", chat_id=7, chat_type="user"))
    prompts = []

    async def ask(**kw):
        prompts.append(kw["messages"][0]["content"])
        rule_applies = "SinOS и IT STEP" in prompts[-1]
        inputs = json.loads(kw["messages"][1]["content"])["inputs"]
        item = {"action": "memory", "reason": "по правилу владельца"} if rule_applies else {
            "action": "new_task", "route": "tech", "brief": "Поправить сборку", "reason": "поручение"}
        return json.dumps({"items": [{"confidence": 0.97, "id": r["id"], **item} for r in inputs]}), {}

    monkeypatch.setattr(dispatch, "chat_async", ask)
    assert dispatch.DEFAULT_RULES in await dispatch.owner_rules()
    await worker.tick()
    assert dispatch.DEFAULT_RULES in prompts[0]
    [got] = await st.rows(repo.RECEIPT)
    assert got["decision"] == "memory" and not got.get("task_id")
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(RoomTaskRow).where(RoomTaskRow.task_id == "vera-inbox-1")))
    assert (await feed.inbox("", "", "", ""))["items"][0]["id"] == "1"


async def test_owner_rules_are_editable_at_runtime(sqlite_db, monkeypatch):
    monkeypatch.setenv("INBOX_OWNER_RULES", "из окружения")
    assert await dispatch.owner_rules() == "из окружения"
    await dispatch.set_owner_rules("  Новое правило  ")
    assert await dispatch.owner_rules() == "Новое правило"


@pytest.mark.parametrize("body", [
    "[messagemediawebpage] Уточнение по входящему №629230 · voice · 20.12.2026 15:49 UTC\n"
    "https://my.zapleo.com/#inbox:629230\n\nЧто именно требуется?\n\n"
    "Ответьте текстом на это сообщение. Я продолжу разбор исходного обращения.",
    "Ответ записан. Продолжаю разбор исходного обращения.",
    "Вопрос Офиса №10 · Покупка\n\nОдобрить?\n\nhttps://my.zapleo.com/#task:main:demo",
    "Gmail\nПросьба перенести встречу.\nПереносим?\n\nПисьмо в Gmail — https://mail.google.com/\n"
    "Вопрос в Пульте — https://my.zapleo.com/#inbox:11\nОтветьте на это сообщение.",
])
async def test_own_question_and_confirmation_are_not_fresh_requests(body):
    meta = {"sender_username": markers.DEFAULT_BOT, "direction": "received", "chat_kind": "private"}
    row = {"source": "telegram", "content": body, "meta": meta}
    assert markers.own_service_notice(row)
    for override in ({"sender_username": "other"}, {"direction": "sent"}, {"chat_kind": "group"}, {"from_me": True}):
        assert not markers.own_service_notice({**row, "meta": {**meta, **override}})
    assert not markers.own_service_notice({**row, "content": body + "\nНовая просьба"})

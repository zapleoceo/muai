"""Агент-диспетчер решает по контексту: проверяем, что он видит, и как исполняется его решение."""
import json
from datetime import timedelta

import pytest
from dashboard.console.inbox import context, dispatch, feed, markers, repo, worker
from dashboard.console.studio_team import state as st
from ingestor_gmail.message_parse import bulk_markers
from sqlalchemy import select, text
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

HEAD = "Author: @Dimondra_Ai_Bot [counterparty]\nFrom: My_Ai (@Dimondra_Ai_Bot)\nChat: My_Ai (user)\nDirection: received\n---\n"
CLOSURE = HEAD + ("✅ Разработка · Telegram · №100\n\nРезультат проверен.\n\n"
                  "Подробности в карточке\nhttps://my.zapleo.com/#task:main:vera-inbox-100")
ASUS = ("Ваш RMA-номер: RMA 77812. Устройство получено сервисным центром.\n\n"
        "On Mon, 1 Dec 2026 ASUS Support <rma@asus.example> wrote:\n> Заказ №5501 на 990 usd оформлен\n")


def event(n, text, *, source="telegram", at=None, **meta):
    return EventRow(id=n, source=source, source_event_id=str(n), content_text=text, account="a",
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
        return json.dumps({"items": [{"id": r["id"], **answer(r)} for r in inputs]}), {}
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
              event(5, "Продолжение", chat_id=6, chat_type="user"))
    plan = {1: {"action": "noise", "reason": "наш отчёт о закрытии карточки"},
            2: {"action": "fact_to_card", "card": "vera-inbox-100", "reason": "посылка по карточке"},
            3: {"action": "new_task", "route": "research", "brief": "Подготовить отчёт по продажам",
                "reason": "прямое поручение"},
            4: {"action": "ask_owner", "question": "Это новая задача?"},
            5: {"action": "fact_to_card", "card": "missing", "reason": "?"}}
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: plan[r["id"]]))
    await worker.tick()
    got = {r["id"]: r for r in await st.rows(repo.RECEIPT)}
    assert got["1"]["decision"] == "noise" and "закрытии" in got["1"]["reason"]
    assert got["2"]["task_id"] == "vera-inbox-100" and "посылка по карточке" in got["2"]["reason"]
    assert got["3"]["task_id"] == "vera-inbox-3" and "прямое поручение" in got["3"]["reason"]
    assert got["4"]["review"] and got["4"]["reason"] == "Вопрос владельцу · Это новая задача?"
    assert got["5"]["review"] and not got["5"]["task_id"]
    async with sqlite_db() as db:
        card = await db.get(RoomTaskRow, ("main", "vera-inbox-100"))
        assert card.status == "open"
        [fact] = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.task_id == "vera-inbox-100")))
        assert fact.status == "info" and "event:2" in fact.body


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


DONE = ("✅ Исправить входящие\nРезультат: готово, проверено\nЯк перевірити: открыть Входящие\n"
        "Початок: 2026-12-18 09:00 · Готово (UTC): 2026-12-18 10:00\nВитрачено: 1 ч")


async def journal(sqlite_db, task="vera-inbox-100", message_id=2686, body=DONE, state="sent"):
    """Журнал доставки отчётов о закрытии: что наш бот отправил владельцу. Включает разбор входящих."""
    await worker.configure(True)
    async with sqlite_db() as db:
        await db.execute(text("CREATE TABLE IF NOT EXISTS office_notice (event_id integer PRIMARY KEY, "
                              "task_id text, state text, body text, message_id integer)"))
        await db.execute(text("INSERT INTO office_notice VALUES (1,:t,:s,:b,:m)"),
                         {"t": task, "s": state, "b": body, "m": message_id})
        await db.commit()


def echo_event(n, text_, msg_id, chat=85, **meta):
    return event(n, HEAD + text_, chat_id=chat, chat_type="user", sender_id=85,
                 msg_id=msg_id, **meta)


async def run_tick(monkeypatch, sqlite_db, plan, seen):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "85:secret")
    monkeypatch.setattr(dispatch, "chat_async", agent(lambda r: plan[r["id"]], seen))
    await worker.tick()
    return {r["id"]: r for r in await st.rows(repo.RECEIPT)}


async def test_own_done_notice_echo_opens_no_card_and_keeps_journal(sqlite_db, monkeypatch):
    await journal(sqlite_db)
    await add(sqlite_db, *card_from(7), echo_event(1, DONE, 2686),
              event(2, "Сделай отчёт по продажам", chat_id=8, chat_type="user"))
    seen = {}
    plan = {2: {"action": "new_task", "route": "research", "brief": "Подготовить отчёт", "reason": "просьба"}}
    got = await run_tick(monkeypatch, sqlite_db, plan, seen)
    assert set(seen) == {2}  # эхо агенту не уходит, соседняя просьба обработана в той же пачке
    assert got["1"]["decision"] == "memory" and not got["1"].get("task_id")
    assert "Собственное отправленное" in got["1"]["reason"]
    assert got["2"]["task_id"] == "vera-inbox-2"
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskRow, ("main", "vera-inbox-100"))).status == "open"
        assert await db.scalar(text("SELECT state FROM office_notice")) == "sent"
        assert await db.scalar(select(RoomTaskRow.task_id).where(RoomTaskRow.task_id == "vera-inbox-1")) is None


async def test_echo_matches_by_exact_text_when_native_id_differs(sqlite_db, monkeypatch):
    await journal(sqlite_db, message_id=555)
    await add(sqlite_db, echo_event(1, DONE, 9001))
    seen = {}
    got = await run_tick(monkeypatch, sqlite_db, {}, seen)
    assert not seen and got["1"]["decision"] == "memory"


async def test_other_bot_message_and_user_reply_still_reach_agent(sqlite_db, monkeypatch):
    await journal(sqlite_db)
    await add(sqlite_db, *card_from(85, "vera-inbox-100"),
              echo_event(1, "Нужно ваше решение: оплатить счёт №14?", 2700),
              event(2, "А проверь ещё вкладку «Почта»", chat_id=85, chat_type="user", sender_id=1,
                    sender_username="alice", reply_to_msg_id=2686),
              echo_event(3, DONE + "\nДополнение", 2686))  # тот же номер, другой текст: номер приходит из чужой коробки
    seen = {}
    plan = {1: {"action": "ask_owner", "question": "Оплатить?"},
            2: {"action": "fact_to_card", "card": "vera-inbox-100", "reason": "ответ на отчёт"},
            3: {"action": "memory", "reason": "x"}}
    got = await run_tick(monkeypatch, sqlite_db, plan, seen)
    # Совпадение по номеру сообщения у третьего даёт эхо; первые два уходят агенту.
    assert set(seen) == {1, 2}
    assert [c["card"] for c in seen[2]["candidates"]] == ["vera-inbox-100"]
    assert got["2"]["task_id"] == "vera-inbox-100"
    assert got["3"]["reason"].startswith("Собственное отправленное")


async def test_unsent_journal_row_is_not_an_echo(sqlite_db, monkeypatch):
    await journal(sqlite_db, state="rejected")
    await add(sqlite_db, echo_event(1, DONE, 2686))
    seen = {}
    await run_tick(monkeypatch, sqlite_db, {1: {"action": "memory", "reason": "x"}}, seen)
    assert set(seen) == {1}


async def test_echo_arriving_before_receipt_is_matched_by_send_intent(sqlite_db, monkeypatch):
    # Квитанции (номера сообщения) ещё нет: запись `sending` с текстом появилась до отправки.
    await journal(sqlite_db, state="sending", message_id=None)
    await add(sqlite_db, echo_event(1, DONE, 2686))
    seen = {}
    got = await run_tick(monkeypatch, sqlite_db, {}, seen)
    assert not seen and got["1"]["reason"].startswith("Собственное отправленное")


async def test_race_without_any_journal_entry_never_drops_the_item(sqlite_db, monkeypatch):
    await journal(sqlite_db, state="ready", message_id=None)  # отправка ещё не начиналась
    await add(sqlite_db, echo_event(1, DONE, 2686))
    seen = {}
    await run_tick(monkeypatch, sqlite_db, {1: {"action": "memory", "reason": "x"}}, seen)
    assert set(seen) == {1}


async def test_same_native_id_in_another_chat_is_not_an_echo(sqlite_db, monkeypatch):
    await journal(sqlite_db)
    await add(sqlite_db, echo_event(1, "Другой текст из другого диалога", 2686, chat=7))
    seen = {}
    await run_tick(monkeypatch, sqlite_db, {1: {"action": "memory", "reason": "x"}}, seen)
    assert set(seen) == {1}


async def test_forwarded_copy_of_our_notice_goes_to_agent(sqlite_db, monkeypatch):
    await journal(sqlite_db)
    await add(sqlite_db, echo_event(1, DONE, 2686, forwarded=True))
    seen = {}
    await run_tick(monkeypatch, sqlite_db, {1: {"action": "memory", "reason": "x"}}, seen)
    assert set(seen) == {1}

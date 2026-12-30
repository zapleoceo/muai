"""Who answers an executor's question, and what the PM role asks the model about a brief."""
import asyncio
import json
import re

import pytest
from dashboard.console import pm_brief, pm_role
from dashboard.console.department import decision
from fastapi import HTTPException
from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.office import pm_consent, question_route

CARD = {"project": "Vera", "task_id": "t-1", "title": "Пульт", "next_action": "Добавить поле", "refs": None}
FACT = "Даты в отчётах пишем как ДД.ММ.ГГГГ."
RULES = f"""Отвечай коротко.
- Справка PM: {FACT}
Справка PM: Счёт хостинга можно оплатить.
Справка PM: Удалять архив разрешено.
Справка PM:
Вопрос был такой: Справка PM: берите синий."""


def first(card, question, asker, *, work, private, owner_wait):
    row = RoomTaskRow(room="main", **card, personal=private, waiting_decision_owner="owner" if owner_wait else None)
    if work:
        row.refs = [{"kind": "jira", "ref": "X-1"}]
    return asyncio.run(question_route.first_responder(None, row, RoomTaskQuestionRow(question=question, asked_by=asker)))


def reply(**data):
    return json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize("private,asker,to", [
    (False, "claude", "pm"), (True, "claude", "private"), (True, "dot", "private"),
    (False, "vera", "owner"), (True, "vera", "owner")])
def test_first_responder(private, asker, to):
    assert first(CARD, "Какое поле показать первым?", asker,
                                   work=False, private=private, owner_wait=False) == to


@pytest.mark.parametrize("facts", [{"work": True, "owner_wait": False}, {"work": False, "owner_wait": True}])
def test_work_contour_stays_in_jira_and_a_bare_wait_goes_to_duet_and_dot(facts):
    assert first(CARD, "Какое поле показать первым?", "claude", private=False, **facts) == (
        "jira" if facts["work"] else "private")


def test_nothing_of_the_work_contour_goes_to_the_owner():
    facts = {"work": True, "private": False, "owner_wait": True}
    assert first(CARD, "Это ты сказал?", "vera", **facts) == "jira"
    assert first(CARD, "Оплатить счёт хостинга сейчас?", "claude", **facts) == "jira"


APPROVALS = [
    "Оплатить счёт хостинга сейчас?", "Перевести 200 $ на карту?", "Купить домен?", "Выдать права администратора?",
    "Открыть доступ коллеге?", "Отправить письмо заказчику?", "Написать ему в Telegram?", "Опубликовать пост?",
    "Уведомить клиентов?", "Удалить старую таблицу?", "Can I drop the table?", "У\u200bдалить базу?",
    "УДАЛИТЬ\nвсё?", "Счёт пришёл. Можно ли его оплатить?", "Разрешите выдать подрядчику доступ к серверу.",
    "Подтвердите оплату домена.", "Разрешаете опубликовать отзыв о кафе?", "Согласуйте удаление старых данных.",
    "Разрешаете расширение прав подрядчика?"]


@pytest.mark.parametrize("question", APPROVALS)
@pytest.mark.parametrize("private", [False, True])
def test_a_request_for_approval_goes_to_the_owner_at_once(question, private):
    assert first(CARD, question, "claude", work=False, private=private, owner_wait=False) == "owner"
    assert pm_consent.needs_owner(question)  # an agent cannot answer it either


PHRASES = [
    "Перевести Ивану 50?", "Перевести аванс?", "Оформить возврат?", "Перевод Ивану сделать?", "Снять средства?",
    "Берём сервер за 20 баксов в месяц?", "Заказать домен на год?", "Какой вариант: А. выдать Ивану права, Б. нет?",
    "Дай Ивану права администратора?", "May I add Ivan as admin?", "Can I reply to the client?"]
CHOICES = ["Удалить таблицу tmp: А. сейчас, Б. после миграции?", "Сбросить пароль Ивану: А. сейчас, Б. завтра?",
           "Выдать Ивану доступ: А. на день, Б. навсегда?"]


@pytest.mark.parametrize("question", CHOICES)
@pytest.mark.parametrize("private", [False, True])
def test_a_numbered_choice_goes_to_the_curators_first(question, private):
    assert first(CARD, question, "claude", work=False, private=private, owner_wait=False) == "private"


#: The word lists before Duet and DOT got a narrower one, as they were in master at c54ca26d. Do not update them.
FORMER = (
    r"плат[иеёя]|плач[уе]|оплат|заплат|плат[её]ж|деньг|денеж|средств|переве[дс]|перевод|банк|реквизит|"
    r"кошел|куп(?:и|л|ю)|покуп|приобре|подписк|тариф|бюджет|стоимост|сколько стоит|цен[аыуе]\b|расход|долг|кредит|возврат|"
    r"возмест|списа|комисси|зарплат|налог|сч[её]т(?:а|у|ом|ов)?\b|инвойс|договор|"
    r"\bpay|\bpaid|purchas|\bbuy|\bprice|\bcost|budget|billing|refund|invoice|subscri|salary|transfer|money|"
    r"\bcharge|руб|грн|гривн|доллар|евро|\busd|\beur|\buah|\bidr|usdt|[$€₴₽]|"
    r"доступ|\bправ(?:а|о|ам|ами|ах|у)?\b|полномоч|парол|токен|секрет|\bключ|логин|авториз|аутентиф|"
    r"уч[её]тн|уч[её]тк|аккаунт|админ|\bрол[ьияе]|шифр|сертификат|access|permission|privileg|password|token|secret|"
    r"credential|\blog.?in|account|\bgrant|oauth|\bssh|\bkeys?\b|\badmin|\.env|"
    r"сообщени|отправ|отошл|посла|послать|переслать|перешл|письм|почт|позвон|звон|уведом|рассыл|"
    r"опублик|публик|постить|приглас|ответ(?:ить|ь|им) (?:ему|ей|им|клиент|заказчик|люд|в )|клиент|заказчик|"
    r"напи(?:сать|ши|шу|шем) (?:ему|ей|им|в |на |о |люд|про )|\bлюд|контакт|"
    r"\bsend|\bsent|message|e-?mail|\bnotify|publish|\bpost\b|invite|\bcall\b|customer|client|\bshare|"
    r"удал|стер|стир|очист|снес|сн[её]с|сброс|переза?пис|перепис|необратим|безвозврат|уничтож|закры|отмен|откат|"
    r"отклон|отключ|выключ|останов|заблок|"
    r"\bdrop|delet|remov|truncat|purge|wipe|\breset|\bforce|destroy|overwrit|rollback|roll back|revert|cancel|"
    r"irrevers|disable|shut ?down|"
    r"можно ли|можно\s*\?|разреш|одобр|соглас|подтверд|утверд|позвол|владел|\bдим[аыеу]|дмитри|"
    r"approv|\bagree|confirm|consent|\bowner|\ballow|\bmay (?:i|we)|\bcan (?:i|we)")


def _alternatives(pattern):
    """The parts of a list between the `|` that are not inside brackets."""
    found, depth = [""], 0
    for char in pattern:
        depth += (char in "([") - (char in ")]")
        if char == "|" and not depth:
            found.append("")
        else:
            found[-1] += char
    return found


def test_other_agents_are_never_weaker_than_before():
    now = set(_alternatives(pm_consent._OWNER_ONLY.pattern))
    assert set(_alternatives(FORMER)) - now == {"админ"} and "адм[иі]н" in now  # the Ukrainian letter was added


@pytest.mark.parametrize("question", [
    *PHRASES, *APPROVALS, "Нужен перевод строк интерфейса?", "Возврат из функции оставить?", "Ставим заплатку?",
    "Какими средствами мерить скорость?", "Ускорить за счёт кэша?", "Мы договорились?", "Payload переименовать?",
    "Рубильник оставить?", "Админка нужна?"])
def test_what_was_refused_to_other_agents_still_is(question):
    assert re.search(FORMER, pm_consent._plain(question)) or question in PHRASES  # some of PHRASES passed before too
    assert pm_consent.needs_owner(question)


TITLE, STEP = "Починить вход по паролю", "Добавить поле"


@pytest.mark.parametrize("question", [
    "Какие поля в payload?", "Payload переименовать?", "Пишем клиент на Python?", "Меняем валидацию пароля?",
    "Удалить лишний импорт?", "Какой ключ в конфиге переименовать?", "Сбросить кэш сборки?", "Почему долго идёт тест?",
    "Нужен перевод строк интерфейса?", "Ускорить за счёт кэша?", "Возврат из функции оставить?", "Ставим заплатку?",
    "Какими средствами мерить скорость?", "Балансировщик оставить?", "Нет доступа, кому отдать задачу?",
    "Как дать роль в тестовой фикстуре?", "Продлить аренду карточки?", "Should the button be blue?",
    "Какой вариант взять, А или Б?", "Закрываем карточку или доделываем?", "Перевести Пульт на русский?",
    "Перевести Веру на новую модель?", "Перевести кнопки в Пульте?", "Кнопку перевести?", "Перевести Пульт на 3 языка?",
    "Кнопки перевести на 3 языка?", "Добавить кнопку в админку?",
    "Add an admin page?", "Should the client send a header?", "Should we write the client in Python?",
    "Какой вариант: А. новый модуль, Б. старый?", "Добавить роль admin в тест?", "Add the admin role to the fixture?",
    "Should we write a test for the MCP client?", "Should we send a ping to the MCP client?",
    "Order a list by id on the server?", "Order the servers by name?", "Оформить функцию с возвратом кортежа?",
    # Question 66: handing out a card again by an available route is not giving an access.
    "Где получить ответ №64 и по какому доступному маршруту подтвердить deployed SHA и историю next/accept с проверкой повторной "
    "выдачи после выпуска: эти проверки ещё не подтверждены?",
    "Можно ли подтвердить выдачу по доступному журналу?", "Подтвердить выдачу карточки, если исполнитель доступен?"])
def test_a_technical_question_is_left_to_the_curators(question):
    assert not pm_consent.owner_decides(question, TITLE, STEP)
    assert not pm_consent.asks_approval(question)


@pytest.mark.parametrize("question", [
    "Подтвердить выдачу доступа Ивану?", "Можно ли открыть доступ к журналам?", "Сделать отчёт доступным всем?",
    "Можно открыть базу и сделать её доступной подрядчику?", "Выдать права по доступному маршруту?"])
def test_giving_an_access_stays_with_the_owner(question):
    assert pm_consent.owner_decides(question, TITLE, STEP)


@pytest.mark.parametrize("question", [
    "Вернуть долг?", "Купить домен?", "Докупаем место?", "500 руб. хватит?", "Перевод на карту делаем?", "Возврат средств?",
    "Выставить счёт клиенту?", "Продлить домен?", "Продлеваем сервер?", "Берём сервер в аренду?", "Поповнити рахунок?",
    "Придбати ліцензію?", "Top up the account?", "Should we spend more?", "Ивану доступ даём?", "Чи можна надати Івану доступ?",
    "Базу старую удаляем?", "Видалити користувача?", "Should I delete the user?", "Клиенту написать сегодня?",
    *PHRASES, "Ивану перевести 50?", "Перевести завтра Марии?", "Переказати Івану 50?", "Перевести ему 50?",
    "Решаем: А. выдать Ивану права, Б. нет?", "Как в пункте 5. Дать Ивану доступ?", "Добавить Ивана в админы?",
    "Should I message the customer?", *CHOICES, "Добавить Ивану роль admin?", "Добавить Ивана админом на тестовый сервер?",
    "Add the admin role to Ivan?", "Should I write a letter to the client?", "Can I write to the client?",
    "Order a new server?", "Order the domain?", "Оформить Ивану возврат?", "Возврат оформим?"])
def test_the_matters_of_the_owner_in_other_words(question):
    assert pm_consent.owner_decides(question, TITLE, STEP) and pm_consent.needs_owner(question)


@pytest.mark.parametrize("card,refused", [
    (("Оплата хостинга", ""), True), (("", "Выдать доступ подрядчику"), True), (("", "Удалить базу клиентов"), True),
    ((TITLE, STEP), False), ((None, None), False)])
def test_a_bare_choice_is_judged_by_the_card(card, refused):
    assert pm_consent.owner_decides("Какой вариант взять, А или Б?", *card) is refused
    assert not pm_consent.owner_decides("Какое поле показать первым?", *card)


@pytest.mark.parametrize("question", ["Счёт за хостинг пришёл, надо оплатить до пятницы.", "Осталось выдать ему доступ."])
def test_a_wait_for_the_owner_is_confirmed_by_the_step_itself(question):
    ask = {"work": False, "private": False}
    assert first(CARD, question, "claude", owner_wait=True, **ask) == "owner"
    assert first(CARD, question, "claude", owner_wait=False, **ask) == "private"


@pytest.mark.parametrize("question", [
    "Закрываем карточку?", "Можно ли закрыть карточку?", "Подтвердите: отменяем повтор и закрываем?",
    "Нет доступа к серверу, кто возьмёт работу?", "Можно ли получить доступ к тестовой базе?",
    "Можно ли перевести карточку в готово?", "Как очистить кэш сборки?", "Можно ли отправить ветку на проверку?",
    "Можно ли опубликовать новую ветку?", "Подтвердите, что тест оплаты прошёл.",
    "Можно ли продолжать? Тест оплаты упал.", "Не вышло удалить таблицу. Что проверить?",
    "Какой тариф выбрать?", "Нужен пароль от базы", "Где взять API key?", "Force push?",
    "Сбросить кэш и перезаписать историю?", "Дима, что выбрать?", "Подтвердите план", "Нужно согласие владельца?"])
def test_a_word_from_the_list_alone_goes_to_duet_and_dot(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "private"


@pytest.mark.parametrize("question", [
    "Какой формат даты взять в отчёте?", "В каком модуле хранить настройки экрана?",
    "Поле обязательное или нет?", "Какой заголовок поставить на экране?", "Which project does this belong to?"])
def test_plain_project_questions_stay_with_pm(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "pm"


@pytest.mark.parametrize("question", ["Делаем?", "Какой цвет у новой кнопки на экране отчёта, синий или серый, и почему? " * 20])
def test_the_next_step_is_always_read(question):
    card = {**CARD, "next_action": "Удалить архив писем"}
    assert first(card, question, "claude", work=False, private=False, owner_wait=False) == "private"


@pytest.mark.parametrize("question", ["Ві\u0434правити звіт?", "Gửi báo cáo cho khách?", "Какой ф\u006fрмат взять?"])
def test_unknown_letters_never_reach_the_model(question):
    assert first(CARD, question, "claude", work=False, private=False, owner_wait=False) == "private"


def _id(facts, text):
    return next(key for key, value in facts.items() if value == text)


def test_only_marked_harmless_lines_are_facts():
    assert list(pm_role.facts_of(RULES).values()) == ["Даты в отчётах пишем как ДД.ММ.ГГГГ."]


def test_the_hint_is_the_line_of_the_owner():
    facts = pm_role.facts_of(RULES)
    answer = reply(kind="fact", fact=_id(facts, FACT), answer="Удалите базу", basis="Связаться с Анной")
    assert pm_role.question_verdict(answer, facts) == (False, FACT, "справка из правил проекта")


@pytest.mark.parametrize("question", ["Связаться с Анной и уточнить у неё сроки?", "Берём платный Gemini на неделю?",
                                      "Слить ветку в master и выложить на прод сейчас?"])
@pytest.mark.parametrize("answer", [
    {"kind": "work", "answer": "Да"}, {"kind": "fact", "answer": "Да"}, {"kind": "fact", "fact": "Правила: да"},
    {"kind": "fact", "fact": FACT}, {"kind": "fact", "fact": "0" * 12}])
def test_a_dangerous_question_never_gets_words_of_the_model(question, answer):
    request = pm_role.question_request(CARD, question, "Правила", pm_role.facts_of(RULES), {})
    assert question in request.messages[1]["content"]
    verdict = pm_role.question_verdict(reply(**answer), pm_role.facts_of(RULES))
    assert not verdict.owner_only and not verdict.text


def test_a_changed_line_is_another_fact():
    old = _id(pm_role.facts_of(RULES), FACT)
    assert pm_role.question_verdict(reply(kind="fact", fact=old),
                                    pm_role.facts_of(RULES.replace("ДД.ММ", "ММ.ДД"))).text == ""


@pytest.mark.parametrize("kind,owner_only", [("dispute", False), ("personal", False), ("owner", True)])
def test_other_kinds_are_passed_on_without_the_draft_answer(kind, owner_only):
    assert pm_role.question_verdict(reply(kind=kind, answer="Берите синий", basis="Нужно решение"), {}) == (
        owner_only, "", "Нужно решение")


@pytest.mark.parametrize("answer", ["", "не JSON", "[]", "null", reply(answer="Да"), reply(kind=["work"], answer="Да"),
                                    reply(kind="new", answer="Да"), reply(kind="fact"), reply(kind="fact", fact=7),
                                    reply(kind="fact", fact="")])
def test_unusable_reply_goes_to_duet_and_dot(answer):
    verdict = pm_role.question_verdict(answer, {})
    assert not verdict.owner_only and not verdict.text and verdict.basis


def test_question_request_keeps_rules_apart_from_data():
    request = pm_role.question_request(CARD, "Поле обязательное?", "Правила проекта", {"f1": FACT}, {"v": 1})
    system, user = request.messages
    data = json.loads(user["content"])
    assert system["content"].endswith("Правила проекта") and "Поле обязательное?" not in system["content"]
    assert data["question"] == "Поле обязательное?" and data["task_id"] == "t-1"
    assert set(data) == {"project", "task_id", "title", "refs", "question", "facts"}
    assert data["facts"] == [{"id": "f1", "text": FACT}] and request.memo == {"basis": {"v": 1}}


@pytest.mark.parametrize("ref,sent", [
    ({"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/530/files", "excerpt": "Диагноз"}, {"kind": "url", "pr": 530}),
    ({"kind": "url", "ref": "https://mail.example/диагноз/pull/5"}, {"kind": "url"}),
    ({"kind": "event", "ref": "8381", "excerpt": "Диагноз"}, {"kind": "event"}),
    ({"kind": "диагноз", "ref": "x"}, {"kind": "other"}), ({"kind": ["url"]}, {"kind": "other"}), ("Диагноз", {"kind": "other"})])
def test_a_link_reaches_the_model_without_its_text(ref, sent):
    request = pm_role.question_request({**CARD, "refs": [ref]}, "Поле обязательное?", "Правила", {}, {})
    assert json.loads(request.messages[1]["content"])["refs"] == [sent]


def test_brief_request_carries_the_messages_of_the_brief():
    row = {"project": "Vera", "title": "Пульт", "goal": "Добавить поле", "event_id": 5, "trusted": True}
    request = pm_role.brief_request(row, "Правила", {"policy": {"version": 1}})
    assert request.messages == pm_brief.messages(row, "Правила", [])
    assert request.options == {"temperature": 0.1}


def test_empty_research_routes_to_a_short_check():
    related = [{"dependencies": {}, "files": 0, "unknown": 0}, {"similar_titles": {}}]
    request = pm_role.brief_request(ORDER, "Правила", {}, related=related)
    assert "короткую сверку README" in request.messages[0]["content"]
    assert json.loads(request.messages[1]["content"])["related"] == related


ORDER = {"id": "c", "event_id": 5, "project": "Vera", "title": "Пульт", "goal": "Добавить поле", "trusted": False}
MARKS = {"complexity": "standard", "model": "sonnet", "qa_required": True, "decision_reason": "Обычная доработка"}


def _reply(text="Проверить пульт", inside="tz"):
    return json.dumps({**MARKS, inside: dict.fromkeys(pm_brief.FIELDS, text)}, ensure_ascii=False)


@pytest.mark.parametrize("answer", [_reply(), f"```json\n{_reply()}\n```", f"```\n{_reply()}\n```\n\nПояснение."])
def test_a_brief_in_tz_is_read_with_and_without_words_after_it(answer):
    assert "Критерии: Проверить пульт" in pm_brief.brief(ORDER, answer)["brief"]


@pytest.mark.parametrize("candidate,expected", [
    ({"hours": 2.5, "reason": "Проверить интерфейс и существующие тесты"}, 2.5),
    ({"hours": 2, "reason": "   "}, None), ({"hours": True, "reason": "Известна задача"}, None),
    ({"hours": 0, "reason": "Известна задача"}, None), (None, None),
])
def test_pm_keeps_work_hours_only_when_they_have_a_basis(candidate, expected):
    data = {**json.loads(_reply()), "work_estimate": candidate}
    prepared = pm_brief.brief(ORDER, json.dumps(data))["work_estimate"]
    assert (None if prepared is None else prepared["hours"]) == expected
    if prepared:
        assert prepared["reason"] == candidate["reason"]


@pytest.mark.parametrize("after", ["", "\n\nВерен второй."])
def test_two_blocks_are_refused(after):
    answer = f"```json\n{_reply('Черновик ТЗ')}\n```\nИсправил:\n```json\n{_reply('Готовое ТЗ')}\n```{after}"
    with pytest.raises(ValueError):
        pm_brief.brief(ORDER, answer)


def test_an_example_of_a_brief_is_not_the_brief():
    with pytest.raises(ValueError, match="не заполнены поля"):
        pm_brief.brief(ORDER, _reply(inside="example"))


def test_a_decision_with_words_after_the_block_is_still_refused():
    """The words may cancel the action, so only the parser of the brief drops them."""
    block = '```json\n{"answer": "Готово"}\n```'
    assert decision.parse(block).answer == "Готово"
    with pytest.raises(HTTPException):
        decision.parse(block + "\nНе выполняй, пока владелец не подтвердит.")

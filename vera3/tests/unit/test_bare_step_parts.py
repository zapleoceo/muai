"""A part of the interface or of the code is deleted by DOT and Duet. Data, mail, files and people stay with the owner."""
from __future__ import annotations

import time

import pytest
from test_one_answer_rule import DUET, _answer, _body, _inbox
from vera_shared.office import answer_rule, pm_consent
from vera_shared.office.bare_step import asks_bare_step, names_data, without_parts

AGENTS = [("claude-duet", None), ("dot", "DOT")]
GIST = "Обсуждение отчёта"
#: An element of the interface or of the code: deleting it loses nothing real.
PARTS = ["Заголовок таблицы лишний. Удалить?", "Кнопка «История» лишняя. Удалить?", "Старый тест базы. Удалить?",
         "Функция чтения таблицы не используется. Удалить?", "Удалить кнопку «История»?", "The history button. Delete?",
         "Таблица интерфейса лишняя. Удалить?"]
#: Data, mail, files and a message: these went to the agents before.
OWNERS = ["Черновики писем клиентов. Удалить?", "Фотографии за 2020 год. Удалить?", "Send now?"]
#: A verb or anything else beside a part of the code names the data again: only a word of data right after it is cut.
OWNERS += ["Тест нашёл письма. Удалить?", "Тест оставил письма. Удалить?", "Тест создал аккаунты. Удалить?",
           "Тест заполнил базу. Удалить?", "Функция выгрузила базу. Удалить?", "Модуль скачал переписку. Удалить?",
           "Импорт загрузил контакты. Удалить?", "Метод собрал данные. Удалить?", "Импорт данных за год. Удалить?",
           "The import created accounts. Delete?", "Module saved backup. Delete?", "Label mail history. Delete?"]
#: A file, recordings, messages and an access are the owner's too.
OWNERS += ["Файл договора. Удалить?", "Записи звонков. Удалить?", "Голосовые сообщения. Удалить?",
           "Доступ к серверу. Удалить?"]
#: An element together with real data: the data decides.
MIXED = ["Кнопка «История» и данные клиентов. Удалить?", "Заголовок таблицы и фотографии за 2020 год. Удалить?",
         "Старый тест базы и черновики писем клиентов. Удалить?"]
#: One sentence: what stays beside the cut part is judged by the data of `bare_step` too. These went to the agents.
MIXED += ["Удалить кнопку «История» и файлы клиентов?", "Удалить кнопку «История» и фотографии за 2020 год?",
          "Удалить кнопку «История» и доступ к серверу?", "Удалить вкладку истории и чаты клиентов?",
          "Удалить заголовок таблицы и переписку с клиентом?", "Удалить функцию чтения таблицы и записи звонков?",
          "Удалить кнопку «Данные клиентов» и сами контакты?", "Delete the table header and all customer contracts?",
          "Delete the data class and customer files?"]
#: Files of clients, the table of a form keeps what the form collected, imported mail and a bare history: in doubt, owner.
OWNERS += ["Удалить файлы клиентов?", "Удалить таблицу формы обратной связи?", "Таблица формы заявок. Удалить?",
           "Таблица формы обратной связи за год. Удалить?", "Импорт писем за 2020 год. Удалить?", "Delete history?"]


#: Data joined to a part, or alone.
JOINED = ["Стереть вкладку истории и документы сотрудников?", "Удалить кнопку «История» и отзывы гостей?",
          "Удалить кнопку «История» и заметки семьи?", "Удалить кнопку «История» и файлы клиентов?",
          "Удалить кнопку «История»; отзывы гостей тоже удалить?", "Удалить кнопку «История»; медкарты детей тоже удалить?",
          "Delete the history button and guest reviews?", "Удалить документы сотрудников?", "Отзывы гостей. Удалить?",
          "Заметки семьи. Удалить?", "Медкарты детей. Удалить?", "Delete staff documents?", "Delete family notes?"]
#: Work on the code with no second thing: the words after a function, a test, a button or an icon describe it.
WORK = ["Удалить кнопку и вкладку «История»?", "Удалить лишний файл из репозитория?", "Удалить файл с кодом?",
        "Удалить файл test_bare_step.py?", "Удалить функцию отправки писем?", "Удалить тест импорта писем?",
        "Удалить кнопку удаления файлов?", "Удалить иконку фото?", "Delete the email test?", "Удалить кнопку «История»?",
        "Удалить лишнюю строку?", "Удалить ветку?"]
#: An unknown word beside a part is not data: what is deleted here is still code or interface.
WORK += ["Удалить функцию parse_rows?", "Удалить метод get_user?", "Удалить переменную timeout?",
         "Удалить тест test_login?", "Удалить падающий тест?", "Delete the flaky test?", "Удалить кнопку закрытия окна?",
         "Удалить иконку в меню?", "Удалить кнопку или скрыть?", "Удалить функцию вместе с тестом?",
         "Удалить модуль целиком?", "Удалить функцию чтения документов?", "Удалить тест отзывов?",
         "Delete the reviews test?"]
#: The earlier answers stay.
KEPT = ["Удалить файлы клиентов?", "Удалить таблицу формы обратной связи?", "Импорт писем за 2020 год. Удалить?",
        "Delete history?", "Черновики писем клиентов. Удалить?", "Send now?"]


@pytest.mark.parametrize("text", JOINED + KEPT)
def test_a_thing_joined_to_a_part_or_data_is_for_the_owner(text):
    assert pm_consent.owner_decides(text, None, None)


@pytest.mark.parametrize("text", WORK)
def test_work_on_the_code_has_no_second_thing(text):
    assert not pm_consent.owner_decides(text, None, None)


@pytest.mark.parametrize("agent,session", AGENTS)
@pytest.mark.parametrize("text", PARTS)
def test_a_part_of_the_interface_or_code_is_for_the_agents(agent, session, text):
    assert not answer_rule.owner_matter(agent, session, text)
    assert not answer_rule.inbox_matter(agent, session, text, GIST)


@pytest.mark.parametrize("agent,session", AGENTS)
@pytest.mark.parametrize("text", OWNERS + MIXED)
def test_data_mail_and_messages_wait_for_the_owner(agent, session, text):
    assert answer_rule.owner_matter(agent, session, text)
    assert answer_rule.inbox_matter(agent, session, text, GIST)


@pytest.mark.parametrize("sentences", [["Send now or wait?"], ["Отправить сейчас или подождать?"],
                                       ["Черновик письма клиенту.", "Удалить?"]])
def test_the_order_of_work_and_our_draft_stay_with_the_agents(sentences):
    assert not asks_bare_step(sentences)


def test_only_a_word_of_data_right_after_a_part_is_cut_out():
    assert without_parts("функция чтения таблицы не используется.").split() == ["не", "используется."]
    assert without_parts("кнопка «история» лишняя.").split() == ["лишняя."]
    assert without_parts("тест заполнил базу.").split() == ["заполнил", "базу."]
    assert without_parts("импорт данных за год.").split() == ["импорт", "данных", "за", "год."]
    assert without_parts("таблица формы заявок.").split() == ["таблица", "формы", "заявок."]


def test_the_data_beside_a_part_is_still_seen():
    assert names_data("удалить кнопку «история» и файлы клиентов?")
    assert names_data("delete the data class and customer files?")
    assert not names_data("удалить кнопку «история»?")
    assert not names_data("удалить функцию чтения таблицы?")


def test_a_long_word_is_read_in_linear_time():
    """The trial words start at a word: before that a long word took the time of its square."""
    sentences = ["ф" * 32000 + ".", "Удалить?"]
    started = time.perf_counter()
    asks_bare_step(sentences)
    assert time.perf_counter() - started < 0.5


RESIDUE_OWNER = [
    "Удалить документы сотрудников и кнопку «История»?",
    "Удалить медкарты детей и вкладку истории?",
    "Отзывы гостей и заголовок таблицы. Удалить?",
    "Удалить кнопку «История» а также документы сотрудников?",
    "Удалить кнопку «История» или документы сотрудников?",
    "Удалить кнопку «История» плюс документы сотрудников?",
    "Удалить кнопку «История» + документы сотрудников?",
    "Удалить кнопку «История» / документы сотрудников?",
    "Удалить кнопку «История» (документы сотрудников)?",
    "Delete the table header & family notes?",
    "Тест базы оставил заметки семьи. Удалить?",
    "Удалить модуль истории болезни детей?",
    "Удалить модуль документы детей?",
    "Удалить кнопку «История»? Документы сотрудников.",
]


@pytest.mark.parametrize("text", RESIDUE_OWNER)
def test_data_before_after_or_beside_a_part_is_for_the_owner(text):
    assert pm_consent.owner_decides(text, None, None)
    for agent, session in AGENTS:
        assert answer_rule.owner_matter(agent, session, text)
        assert answer_rule.inbox_matter(agent, session, text, GIST)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", RESIDUE_OWNER)
async def test_real_inbox_refuses_the_mixed_question(sqlite_db, text):
    ident = await _inbox(text)
    with pytest.raises(ValueError, match="решает только Дима"):
        await _answer(ident, "Да", DUET)
    assert (await _body(ident))["status"] == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", WORK + PARTS)
async def test_real_inbox_allows_the_pure_work_question(sqlite_db, text):
    ident = await _inbox(text)
    assert await _answer(ident, "Да", DUET)
    assert (await _body(ident))["status"] != "open"


@pytest.mark.parametrize("fragment", ["кнопка «» ", "кнопка « "])
def test_repeated_quotes_are_read_in_linear_time(fragment):
    text = "Удалить " + fragment * (32000 // len(fragment)) + "?"
    started = time.perf_counter()
    pm_consent.owner_decides(text, None, None)
    assert time.perf_counter() - started < 0.5

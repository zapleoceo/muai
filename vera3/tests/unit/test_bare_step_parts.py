"""A part of the interface or of the code is deleted by DOT and Duet. Data, mail, files and people stay with the owner."""
from __future__ import annotations

import time

import pytest
from vera_shared.office import answer_rule
from vera_shared.office.bare_step import asks_bare_step

AGENTS = [("claude-duet", None), ("dot", "DOT")]
GIST = "Обсуждение отчёта"
#: An element of the interface or of the code: deleting it loses nothing real.
PARTS = ["Заголовок таблицы лишний. Удалить?", "Кнопка «История» лишняя. Удалить?", "Старый тест базы. Удалить?",
         "Функция чтения таблицы не используется. Удалить?"]
#: Data, mail, files and a message: these went to the agents before.
OWNERS = ["Черновики писем клиентов. Удалить?", "Фотографии за 2020 год. Удалить?", "Send now?"]
#: An element together with real data: the data decides.
MIXED = ["Кнопка «История» и данные клиентов. Удалить?", "Заголовок таблицы и фотографии за 2020 год. Удалить?",
         "Старый тест базы и черновики писем клиентов. Удалить?"]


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


def test_a_long_word_is_read_in_linear_time():
    """The trial words start at a word: before that a long word took the time of its square."""
    sentences = ["ф" * 32000 + ".", "Удалить?"]
    started = time.perf_counter()
    asks_bare_step(sentences)
    assert time.perf_counter() - started < 0.5

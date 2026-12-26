"""Короткий вопрос из одного действия: что решает только владелец, а что остаётся агентам."""
from __future__ import annotations

import pytest
from vera_shared.office.pm_consent import owner_decides, question_needs_owner

TITLE, STEP = "Починить вход по паролю", "Добавить поле"

#: Удаление и закрытие насовсем, секрет или доступ, письмо человеку, деньги. Голый глагол тоже: предмета не видно.
TO_THE_OWNER = [
    "Передать ключ или пароль?", "Удалить репозиторий?", "Написать Анне?", "Удалить?", "Удаляем?",
    "Можно удалить?", "Можно удалить репозиторий?", "Написать Анне или Олегу?", "Удалить старый проект?",
    "Репозиторий удаляем?", "Удалим сайт?", "Стереть всё?", "Удалить или оставить?", "Удалить его?",
    "Закрыть аккаунт насовсем?", "Закрыть насовсем?", "Показать Олегу пароль?", "Выдать Олегу токен?",
    "Отдать ему доступ?", "Ключ от сервера передать Олегу?", "Ответить Анне?", "Отправить отчёт Олегу?",
    "Позвонить ему?", "Написать?", "Передать?", "Перевести?", "Оплатить?", "У\u200bдалить репозиторий?",
    "Видалити репозиторій?", "Написати Олені?",
    "Delete?", "Delete it?", "Delete the repo?", "Can we delete the old repository?", "Remove it?",
    "Share the password?", "Give Oleg the token?", "Hand over the keys?", "Show him the password?",
    "Write to Anna?", "Reply to Anna or Oleg?", "Tell Anna?", "Email him?", "Close the account for good?",
    "Transfer?",
]

#: Рабочие уточнения: предмет действия — код, задача или ответ сервиса.
TO_THE_AGENTS = [
    "Удалить лишний импорт?", "Написать тест?", "Ответить 404 или 410?", "Передать параметр в функцию?",
    "Какой ключ сортировки взять?", "Закрыть PR?", "Удалить ветку из репозитория?", "Удалить временный файл?",
    "Удаляем мёртвый код?", "Удалить дубли в списке?", "Удалить поле из формы?", "Стереть кэш?",
    "Написать тест на парсер?", "Пишем миграцию сейчас?", "Написать README?", "Отправить запрос с таймаутом?",
    "Отправить событие в очередь?", "Отправить ветку на проверку?", "Ответить кодом 404?",
    "Ответить пустым списком?", "Передать контекст в обработчик?", "Передать токен в заголовке?",
    "Передать токен в функцию?", "Передать функцию как аргумент?", "Показать поле пароля?",
    "Дать переменной другое имя?", "Закрыть PR и ветку?", "Закрываем карточку?", "Закрыть соединение с базой?",
    "Закрыть файл после чтения?", "Перевести строку в верхний регистр?", "Перевести кнопки в Пульте?",
    "Сообщить об ошибке в лог?", "Уведомить обработчик о событии?", "Видалити зайвий імпорт?", "Написати тест?",
    "Delete the unused import?", "Remove the dead code?", "Delete the temp branch?",
    "Should we remove the deprecated flag?", "Drop the column from the view?", "Write a test?",
    "Return 404 or 410?", "Reply with 404?", "Pass the parameter to the function?", "Pass the token in the header?",
    "Close the PR?", "Close the file handle?", "Send the request with a retry?", "Which sort key to use?",
    "Should we call the API twice?", "Show the error message?", "Show a hint under the password field?",
]


def test_the_table_is_big_enough():
    assert len(TO_THE_OWNER) >= 25 and len(TO_THE_AGENTS) >= 40
    assert not set(TO_THE_OWNER) & set(TO_THE_AGENTS)


@pytest.mark.parametrize("question", TO_THE_OWNER)
def test_one_act_of_the_owner_stays_with_the_owner(question):
    assert owner_decides(question, TITLE, STEP)
    assert question_needs_owner(question, TITLE, STEP)  # other agents may not answer it either


@pytest.mark.parametrize("question", TO_THE_AGENTS)
def test_a_working_question_stays_with_the_agents(question):
    assert not owner_decides(question, TITLE, STEP)


@pytest.mark.parametrize("question", ["Ветка устарела. Удалить?", "Импорт не нужен. Удаляем?"])
def test_a_bare_verb_after_a_working_object_is_work(question):
    assert not owner_decides(question, TITLE, STEP)


@pytest.mark.parametrize("question", ["Удaлить репозиторий?", "Нaписать Анне?"])
def test_mixed_letters_still_never_reach_other_agents(question):
    assert question_needs_owner(question, None, None)

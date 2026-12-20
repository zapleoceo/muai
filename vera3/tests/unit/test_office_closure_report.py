"""Ordinary closure reports use only the actual card and its closing event."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.office_report import closure_report, render_closure_notice

NOW = datetime(2026, 12, 15, 18, 30)


def test_readable_summary_closer_and_local_time_independent_of_creator_and_owner():
    task = RoomTaskRow(task_id="a/b", title="Уведомления о задачах", responsible="PM",
                       created_by="creator", holder_session="old_session")
    event = RoomTaskEventRow(at=NOW, session="Acer_Vera", agent="dot", text=(
        "PR #198 https://example.org/123\n"
        "SHA 0012abcde\nРезультат: Уведомления приходят сразу. "
        "Проверки: 45 passed.\nD:\\private\\details.txt"))
    body = closure_report(task, event, NOW - timedelta(minutes=15))
    assert "Уведомления о задачах" in body and "Уведомления приходят сразу." in body
    assert "Acer_Vera" in body and "16.12.2026 в 01:15 (UTC+7)" in body
    assert "Нет данных об учтённых затратах" in body
    assert body.splitlines()[0].endswith("/#task:main:a%2Fb")
    for value in ("dot", "old_session", "creator", "PM", "PR", "example", "0012", "passed", "private"):
        assert value not in body


def test_no_fabricated_duration_result_or_price_when_evidence_missing():
    task = RoomTaskRow(task_id="closed", title=None, last_progress_text="status: done")
    event = RoomTaskEventRow(at=NOW, text="pytest -q\n15 passed\nГотово")
    for first in (None, NOW + timedelta(seconds=1)):
        body = closure_report(task, event, first)
        assert "без описания результата" in body and "Время начала не записано" in body
        assert "Исполнитель не указан" in body and "прошло" not in body and "$" not in body


def test_secret_redaction_before_clipping_and_progress_fallback():
    task = RoomTaskRow(task_id="a", title="Смена пароля", last_progress_text=(
        "Письма больше не дублируются.\npassword=secret_pass"))
    event = RoomTaskEventRow(at=NOW, text="status: done", agent="claude")
    body = closure_report(task, event, NOW.replace(tzinfo=UTC))
    assert "Письма больше не дублируются." in body and "claude" in body
    event.text = "Проверили доступ password=secret_pass " + "q" * 5000
    body = closure_report(task, event, NOW)
    assert "Проверили доступ" in body and "secret_pass" not in body and len(body) < 800


def test_code_and_log_lines_are_not_the_result():
    task = RoomTaskRow(task_id="short", title="Тесты формы")
    event = RoomTaskEventRow(at=NOW, text="~~~\nstatus: ok\n~~~\nВосстановить архив не удалось.")
    body = closure_report(task, event, NOW)
    assert "Тесты формы" in body and "Восстановить архив не удалось." in body
    assert "status" not in body


def test_only_declared_actual_task_total_from_closing_executor_is_used():
    card = RoomTaskRow(task_id="pay", title="Счёт на 300 USD",
                       last_progress_text="Фактические расходы: 50 USD")
    for field in ("Фактические расходы: 0,004 USD", "Списано за задачу: $2.51",
                  "Фактические затраты по задаче — 0 EUR"):
        event = RoomTaskEventRow(at=NOW, text=f"{field}\nДокумент подготовлен.")
        body = closure_report(card, event, NOW)
        amount = field.split(" — ")[-1].split(": ")[-1]
        assert f"Затраты по отчёту исполнителя — {amount}" in body and body.count(amount) == 1
        assert "Документ подготовлен." in body and "50 USD" not in body
    for text in ("Бюджет 40 USD", "Оценка затрат: 10 USD", "Фактические расходы: около $5",
                 "Фактические расходы: 7 USD\nСписано за задачу: $10",
                 "~~~\nФактические расходы: $55\n~~~", "Фактические затраты: 5.00", ""):
        body = closure_report(card, RoomTaskEventRow(at=NOW, text=text), NOW)
        assert "Нет данных об учтённых затратах" in body


def test_result_keeps_the_outcome_and_limits_after_opening_instructions():
    task = RoomTaskRow(task_id="demo", title="Финансы. Внутренняя пометка.")
    note = ("В пульте откройте «Финансы». В сводке появились поступления и расходы по месяцам. "
            "Можно выбрать период, валюту и посмотреть подробности по категориям. "
            "Импорт из банка пока не подключён. Переводы не выполняются. "
            "Числа в примере приведены за 15.12.2026.")
    body = closure_report(task, RoomTaskEventRow(at=NOW, text=note), NOW)
    assert body.split("\n\n")[:2] == ["✅ Финансы. · Карточка https://my.zapleo.com/#task:main:demo", note]


def test_summary_filters_later_technical_fragments_and_secret_only_notes():
    task = RoomTaskRow(task_id="demo", last_progress_text="Архив готов. Ссылка не истекла.")
    event = RoomTaskEventRow(at=NOW, text=(
        "Результат: Архив готов.\nПроверки: 21 passed.\n"
        "PR #120 merged\nSHA 123abcd\nhttps://example.org/log\n~~~\nraw logs\n~~~\n"
        "password=example_value\nAPI_KEY=demo_value\n"
        "Рассылка не запускалась.\nФактические расходы: 5 USD"))
    body = closure_report(task, event, NOW)
    assert body.split("\n\n")[1] == "Архив готов. Рассылка не запускалась."
    assert body.count("5 USD") == 1
    event.text = "CI: green\npassword=example_value"
    assert closure_report(task, event, NOW).split("\n\n")[1] == task.last_progress_text


def test_long_report_reserves_space_for_late_negative_outcomes():
    task = RoomTaskRow(task_id="demo")
    note = ("Импорт настроен. " + "Можно изменить период. " * 24
            + "Рассылка не включена. Доступ только для чтения.")
    result = closure_report(task, RoomTaskEventRow(at=NOW, text=note), NOW).split("\n\n")[1]
    assert len(result) <= 320
    assert result.startswith("Импорт настроен.")
    assert result.endswith("Рассылка не включена. Доступ только для чтения.")


def test_long_single_sentence_and_unbroken_word_stay_in_budget():
    task = RoomTaskRow(task_id="demo", title="А" * 180)
    for note in ("Проверили " + "все разделы " * 30 + "но отчёт не сохранился.", "я" * 400):
        body = closure_report(task, RoomTaskEventRow(at=NOW, text=note), NOW)
        title, result = body.split("\n\n")[:2]
        assert len(title.removeprefix("✅ ").split(" · Карточка ", 1)[0]) <= 150
        assert 1 < len(result) <= 320
        if "не сохранился" in note:
            assert "не сохранился" in result


def test_summary_keeps_limits_after_a_semicolon_and_removes_inline_credentials():
    note = ("Отчёт готов; доступ не выдан.\n"
            "CI: success\nAuthorization: Bearer demo_value\n"
            "Список обновлён API_KEY=sample_value")
    body = closure_report(RoomTaskRow(task_id="demo"), RoomTaskEventRow(at=NOW, text=note), NOW)
    assert body.split("\n\n")[1] == "Отчёт готов; доступ не выдан. Список обновлён"


def test_a_secret_in_the_middle_cannot_swallow_the_following_negation():
    note = ("Сводка готова. password=sample_value. Письмо не отправлено.\n"
            "api_key=abc\nИстория сохранена.")
    body = closure_report(RoomTaskRow(task_id="demo"), RoomTaskEventRow(at=NOW, text=note), NOW)
    assert body.split("\n\n")[1] == "Сводка готова. Письмо не отправлено. История сохранена."


def test_explicit_result_and_restriction_outrank_a_long_introduction():
    note = ("Описание раздела. " * 25 + "Итог: экспорт включён. Печать пока недоступна.")
    body = closure_report(RoomTaskRow(task_id="demo"), RoomTaskEventRow(at=NOW, text=note), NOW)
    assert body.split("\n\n")[1].endswith("экспорт включён. Печать пока недоступна.")


def test_long_labelled_outcome_cannot_displace_a_short_limitation():
    note = "Результат: Список обновлён " + "для всех групп " * 25 + ". Рассылка не запущена."
    body = closure_report(RoomTaskRow(task_id="demo"), RoomTaskEventRow(at=NOW, text=note), NOW)
    summary = body.split("\n\n")[1]
    assert summary.startswith("Список обновлён") and summary.endswith("Рассылка не запущена.")
    assert len(summary) <= 320


def test_short_negation_after_field_label_is_not_a_credential():
    note = ("Канал создан. Токен: не выдан.\nСсылка https://example.org/123\n"
            "API_KEY=abc\nАктивация не выполнена.")
    body = closure_report(RoomTaskRow(task_id="demo"), RoomTaskEventRow(at=NOW, text=note), NOW)
    assert body.split("\n\n")[1] == "Канал создан. Токен: не выдан. Активация не выполнена."


def test_inbox_number_is_one_header_link_and_plain_fallback_keeps_url():
    task = RoomTaskRow(task_id="vera-inbox-627937", title="Ответить A & B · №627937")
    event = RoomTaskEventRow(at=NOW, session="<Исполнитель>", text="Готов отчёт <ok> & подтверждение")
    html, plain = render_closure_notice(closure_report(task, event, NOW), task.task_id)
    url = "https://my.zapleo.com/#task:main:vera-inbox-627937"
    assert html.splitlines()[0] == f'✅ Ответить A &amp; B · <a href="{url}">№627937</a>'
    assert plain.splitlines()[0] == f"✅ Ответить A & B · №627937 {url}"
    assert "Готов отчёт &lt;ok&gt; &amp; подтверждение" in html and "&lt;Исполнитель&gt;" in html
    assert html.count("<a ") == 1 and plain.count(url) == 1
    assert "Подробности в карточке" not in html and "Подробности в карточке" not in plain


def test_pending_legacy_report_moves_only_matching_card_footer_to_header():
    url = "https://my.zapleo.com/#task:main:vera-inbox-42"
    legacy = f"✅ Проверить <текст>\n\nОтвет готов.\n\nПодробности в карточке\n{url}"
    html, plain = render_closure_notice(legacy, "vera-inbox-42")
    assert html.splitlines()[0] == f'✅ Проверить &lt;текст&gt; · <a href="{url}">№42</a>'
    assert plain.splitlines()[0] == f"✅ Проверить <текст> · №42 {url}"
    assert "Подробности в карточке" not in html
    unlinked, fallback = render_closure_notice(legacy, "vera-inbox-43")
    assert "<a " not in unlinked and fallback == legacy

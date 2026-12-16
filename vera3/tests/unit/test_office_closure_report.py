"""Ordinary closure reports use only the actual card and its closing event."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.office_report import closure_report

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
    assert "Нет данных об учтённых затратах" in body and body.endswith("/main/a%2Fb")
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

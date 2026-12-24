"""Лимит подписки в выводе CLI: узнаём известные строки, остальное остаётся обычным сбоем."""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from room_limits import SubscriptionLimit, find_limit  # noqa: E402

KYIV = timezone(timedelta(hours=2))
NOW = datetime(2026, 12, 18, 10, tzinfo=KYIV)
#: Текст записан с production AIbroker 18.12.2026. Поток и код выхода без --json не проверены.
CODEX = ("You\u2019ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase "
         "more credits or try again at Dec 23rd, 2026 10:40 AM.")


@pytest.mark.parametrize(("line", "reset"), [
    (CODEX, datetime(2026, 12, 23, 10, 40, tzinfo=KYIV)),
    ("ERROR: " + CODEX, datetime(2026, 12, 23, 10, 40, tzinfo=KYIV)),
    # Ниже формы из тестов AIbroker по документации, живым запуском не подтверждены.
    ("You've hit your usage limit, try again at 10:40 PM.", datetime(2026, 12, 18, 22, 40, tzinfo=KYIV)),
    ("You've hit your usage limit, try again in 4 days 3 hours 12 minutes.",
     NOW + timedelta(days=4, hours=3, minutes=12)),
    ("You've hit your weekly limit \u00b7 resets Dec 20, 8pm (UTC)", datetime(2026, 12, 20, 20, tzinfo=UTC)),
    ("You've hit your session limit \u00b7 resets 3:45pm", datetime(2026, 12, 18, 15, 45, tzinfo=KYIV)),
    ("You've hit your Opus limit \u00b7 resets Mon 12:00am", datetime(2026, 12, 21, tzinfo=KYIV)),
    ("5-hour limit reached \u2219 resets 1pm (UTC)", datetime(2026, 12, 18, 13, tzinfo=UTC)),
    ("You've hit your limit \u00b7 resets 3:45pm (Europe/Kyiv)", datetime(2026, 12, 18, 15, 45, tzinfo=KYIV)),
    ("You\u2019ve hit your limit", None),
    ("Claude AI usage limit reached|1766300000", None),
    ("Claude AI usage limit reached", None),
    ("weekly limit reached; resets at 2026-12-23T10:40:00Z", datetime(2026, 12, 23, 10, 40, tzinfo=UTC)),
])
def test_known_limit_answers(line, reset) -> None:
    expected = SubscriptionLimit(reset.timestamp() if reset else None)
    assert find_limit(1, "", f"progress\n{line}\n", NOW) == expected
    assert find_limit(1, line, "", NOW) == expected


def test_epoch_reset_and_night_rollover() -> None:
    at = int(NOW.timestamp()) + 3600
    assert find_limit(1, f"Claude AI usage limit reached|{at}", "", NOW) == SubscriptionLimit(at)
    late = NOW.replace(hour=23)
    assert find_limit(1, "5-hour limit reached, resets 1am", "", late) == SubscriptionLimit(
        (late + timedelta(hours=2)).timestamp())


@pytest.mark.parametrize("tail", [
    "resets 9am", "resets Dec 1, 9am", "resets Jan 30, 9am", "resets Feb 30, 9am", "resets 13pm",
    "resets Foo 9am", "resets 2026-12-01T00:00:00Z", "soon"])
def test_unusable_reset_time_is_unknown_not_guessed(tail) -> None:
    assert find_limit(1, f"weekly limit reached, {tail}", "", NOW) == SubscriptionLimit(None)


@pytest.mark.parametrize("text", [
    "", "segfault", "rate limit exceeded", "429 Too Many Requests", "You've hit your context limit",
    "You've hit your limit of 10 open files", "You've hit your limits",
    "The tool exceeded the session limit of 10 MB", "weekly limit", "credit balance is too low",
    "Fixed the message 'usage limit reached' in the parser", "> usage limit reached",
    "usage limit reached\n" + "later work\n" * 6])
def test_other_errors_stay_ordinary_failures(text) -> None:
    assert find_limit(1, text, text, NOW) is None


def test_success_counts_only_when_the_limit_is_the_whole_answer() -> None:
    assert find_limit(0, "Done.\nusage limit reached", "", NOW) is None
    assert find_limit(0, CODEX, "", NOW) is not None


@pytest.mark.parametrize("line", [
    "You've hit your limit \u00b7 resets 3:45pm (Europe/Kyiv)",
    "You've hit your weekly limit \u00b7 resets Dec 20, 8pm (UTC)",
    "5-hour limit reached \u2219 resets 1pm", "Claude AI usage limit reached|1766300000",
    "You've hit your usage limit, try again in 4 days 3 hours 12 minutes.",
    "weekly limit reached; resets at 2026-12-23T10:40:00Z"])
def test_whole_cli_answer_counts_even_with_code_zero(line) -> None:
    assert find_limit(0, line, "", NOW) is not None


@pytest.mark.parametrize("line", [
    "Usage limit reached is now handled by the parser.", "You've hit your limit, so I moved the card back.",
    "5-hour limit reached: resets at 3pm, and the listener waits for it",
    "You've hit your usage limit. Visit the settings page"])
def test_prose_about_a_limit_is_not_a_limit_when_the_code_is_zero(line) -> None:
    assert find_limit(0, line, "", NOW) is None

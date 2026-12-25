"""Монитор не должен слать пару сообщений на каждый скачок метрики.

02.09.2026 память на хосте прыгала 31% ↔ 95% каждые 10-20 минут (локальная
vision-модель брокера грузит ~5 ГБ, ловит OOM, грузится снова). На каждый
скачок уходила пара «⚠️ RAM 93%» → «✅ RAM back to 31%»: четырнадцать
сообщений за пять часов при ОДНОЙ непрерывной аварии.

Дыра была в `recover()`: он срабатывал по первой же удачной выборке и стирал
state-файл, который заодно служит отметкой throttle, — то есть каждый цикл
alert→recover→alert начинался с чистого листа. Правка 06.08.2026 закрыла
только сторону алерта.

Скрипт гоняется по-настоящему, с подставными curl/logger: логика живёт в bash.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

MONITOR = Path(__file__).resolve().parents[2] / "scripts" / "vera3-monitor.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


def _run(tmp_path: Path, steps: list[str], *, office_rc: int = 0,
         reply: str = '{"ok":true}') -> list[str]:
    """Прогнать последовательность проверок; вернуть ушедшие в TG сообщения."""
    sent = tmp_path / "sent.txt"
    # Git Bash prepends its own curl to PATH. Stub commands inside the shell
    # before sourcing the real monitor, so no platform can reach Telegram.
    stub = r"""
        curl() { printf '%s\0' "$@" >> "$TRACE_FILE"; cat >> "$TRACE_FILE.stdin"; printf '%s' "$REPLY_BODY"; }
        logger() { printf '%s\n' "$*" >> "$TRACE_FILE.log"; }
        docker() {
            case "$*" in *monitor_notice*)
                printf '%s\0' "${@: -2}" >> "$TRACE_FILE.office"
                return "$OFFICE_RC" ;;
            esac
        }
        source "$0" "$@"
    """
    env_file = tmp_path / "env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=sekret-token\nOWNER_TELEGRAM_ID=1\n", encoding="utf-8")

    env = dict(os.environ)
    env["TRACE_FILE"] = sent.as_posix()
    env["OFFICE_RC"] = str(office_rc)
    env["REPLY_BODY"] = reply
    env["ENV_FILE"] = env_file.as_posix()
    env["STATE_DIR"] = (tmp_path / "state").as_posix()
    subprocess.run(["bash", "-c", stub, MONITOR.as_posix(), "--selftest-notify", *steps],
                   capture_output=True, text=True, env=env, timeout=60, check=True)
    if not sent.exists():
        return []
    out = []
    for argument in sent.read_text(encoding="utf-8").split("\0"):
        if not argument.startswith("text="):
            continue
        assert "%0A" not in argument
        if argument.startswith("text=⚠️ Вера\n"):
            out.append("alert")
        elif argument.startswith("text=✅ Вера · восстановление\n"):
            out.append("recover")
        else:
            pytest.fail("Неизвестный формат уведомления монитора")
    return out


def _office(tmp_path: Path) -> list[tuple[str, str]]:
    """Попытки сообщить в Офис: (событие из message_id, текст)."""
    trace = tmp_path / "sent.txt.office"
    if not trace.exists():
        return []
    args = trace.read_text(encoding="utf-8").split("\0")[:-1]
    out = []
    for message_id, body in zip(args[::2], args[1::2], strict=True):
        source, key, event, hour = message_id.split(":")
        assert (source, key, len(hour)) == ("monitor", "migrations_drift", 10)
        out.append((event, body))
    return out


def test_single_blink_says_nothing(tmp_path):
    """Одна упавшая проверка — ещё не авария (monitor_fail_streak=2)."""
    assert _run(tmp_path, ["fail", "ok"]) == []


def test_sustained_failure_alerts_once(tmp_path):
    assert _run(tmp_path, ["fail", "fail", "fail", "fail"]) == ["alert"]


def test_recovery_needs_a_streak_not_one_good_sample(tmp_path):
    """Ровно баг 02.09: авария мигает, и на каждый проблеск уходит «✅»."""
    steps = ["fail", "fail"] + ["ok", "fail", "fail"] * 3
    assert _run(tmp_path, steps) == ["alert"]


def test_recovery_is_announced_after_enough_calm(tmp_path):
    assert _run(tmp_path, ["fail", "fail", "ok", "ok", "ok"]) == ["alert", "recover"]


def test_alert_can_fire_again_after_a_real_recovery(tmp_path):
    """Гашение не должно запирать монитор: новая авария обязана прозвучать."""
    steps = ["fail", "fail", "ok", "ok", "ok", "fail", "fail"]
    assert _run(tmp_path, steps) == ["alert", "recover", "alert"]


def test_disk_runway_and_usage_share_an_incident(tmp_path):
    # Short pressure spikes, then three sustained bad readings by either metric.
    steps = ["disk-85-9", "disk-84-8"] * 2 + ["disk-86-6", "disk-84-5", "disk-85-6"]
    steps += ["disk-84-8", "disk-85-7", "disk-82-8"] + ["disk-82-9"] * 6
    assert _run(tmp_path, steps) == ["alert", "recover"]


def test_disk_severity_bypasses_reminders_and_recovers_once(tmp_path):
    steps = ["disk-86-5"] * 3 + ["disk-92-0", "disk-91-0", "disk-92-0", "disk-97-0", "disk-97-0"]
    steps += ["disk-88-4"] * 3 + ["disk-80-12"] * 6
    assert _run(tmp_path, steps) == ["alert", "alert", "alert", "recover"]
    assert _office(tmp_path) == []  # настоящая авария остаётся у владельца


def test_disk_critical_immediate_even_after_a_recent_warning_recovery(tmp_path):
    steps = ["disk-85-8"] * 3 + ["disk-82-10"] * 6 + ["disk-86-8"] * 3 + ["disk-92-0"]
    assert _run(tmp_path, steps) == ["alert", "recover", "alert"]


def test_disk_legacy_files_have_one_recovery(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    for name in ("disk_warn", "disk_runway", "disk_critical"):
        (state / name).write_text("9999999999", encoding="ascii")
    assert _run(tmp_path, ["disk-81-11"] * 9) == ["recover"]


def test_migrations_wait_for_stable_status_and_notify_on_changed_issue(tmp_path):
    steps = ["drift-a"] * 2 + ["drift-"] + ["drift-a"] * 4 + ["drift-"] * 3
    steps += ["drift-a"] * 3 + ["drift-b"] * 3 + ["drift-a"] * 3 + ["drift-"] * 6
    assert _run(tmp_path, steps) == []  # владельцу — ничего
    first, second, last = _office(tmp_path)
    assert first[1] == "Миграции расходятся с учётом: a"
    assert second[1] == "Миграции расходятся с учётом: b" and first[0] != second[0]
    assert last == ("ok", "Учёт миграций сходится с репозиторием.")


def test_recurrent_migration_does_not_reset_the_reminder(tmp_path):
    steps = ["drift-a"] * 3 + ["drift-"] * 6 + ["drift-a"] * 3
    assert _run(tmp_path, steps) == []
    assert len(_office(tmp_path)) == 2


def test_undelivered_migration_notice_is_retried_not_lost(tmp_path):
    assert _run(tmp_path, ["drift-a"] * 4, office_rc=1) == []
    assert len(_office(tmp_path)) == 2  # третий и четвёртый замеры
    assert _run(tmp_path, ["drift-a"] * 3) == []
    assert len(_office(tmp_path)) == 3  # доставлено, дальше действует пауза
    assert _run(tmp_path, ["drift-"] * 7, office_rc=1) == []
    assert _run(tmp_path, ["drift-"] * 2) == []
    assert [event for event, _ in _office(tmp_path)[3:]] == ["ok"] * 3


@pytest.mark.parametrize("reply", ['{"ok":false}', ""])
def test_unconfirmed_owner_message_is_retried_until_confirmed(tmp_path, reply):
    assert len(_run(tmp_path, ["fail"] * 4, reply=reply)) == 3  # по разу на проход
    assert not (tmp_path / "state" / "selftest").exists()
    (tmp_path / "sent.txt").unlink()
    assert _run(tmp_path, ["fail"] * 3) == ["alert"]


def test_unconfirmed_recovery_keeps_the_incident_open(tmp_path):
    assert _run(tmp_path, ["fail", "fail"]) == ["alert"]
    _run(tmp_path, ["ok"] * 3, reply="")
    assert (tmp_path / "state" / "selftest").exists()
    _run(tmp_path, ["ok"])
    assert not (tmp_path / "state" / "selftest").exists()


def test_token_stays_out_of_argv_and_log(tmp_path):
    _run(tmp_path, ["fail", "fail"], reply="")
    assert "sekret-token" in (tmp_path / "sent.txt.stdin").read_text(encoding="utf-8")
    for name in ("sent.txt", "sent.txt.log"):
        assert "sekret-token" not in (tmp_path / name).read_text(encoding="utf-8")

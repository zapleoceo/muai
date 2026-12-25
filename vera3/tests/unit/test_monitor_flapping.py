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
import time
from pathlib import Path

import pytest

MONITOR = Path(__file__).resolve().parents[2] / "scripts" / "vera3-monitor.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


def _run(tmp_path: Path, steps: list[str], *, office_rc: int = 0,
         reply: str = '{"ok":true}', hour: int = 12, grace: int = 15) -> list[str]:
    """Прогнать проверки; вернуть попытки доставки по порядку, в оба адреса."""
    trace = tmp_path / "trace"
    trace.unlink(missing_ok=True)
    # Git Bash prepends its own curl to PATH. Stub commands inside the shell
    # before sourcing the real monitor, so no platform can reach Telegram.
    stub = r"""
        curl() {
            cat >> "$TRACE_FILE.stdin"
            printf '%s\0' "$@" >> "$TRACE_FILE.argv"
            printf 'owner\0%s\0' "${@: -1}" >> "$TRACE_FILE"
            printf '%s' "$REPLY_BODY"
        }
        logger() { printf '%s\n' "$*" >> "$TRACE_FILE.log"; }
        docker() {
            case "$*" in *monitor_notice*)
                printf '%s\0' "${@: -2}" >> "$TRACE_FILE"
                return "$OFFICE_RC" ;;
            esac
        }
        monitor="$1"; shift
        source "$monitor" "$@"
    """
    # Файлом, а не через bash -c: на Windows передача аргумента съедает косую
    # черту, и заглушка вела бы себя не так, как на Linux.
    runner = tmp_path / "stub.sh"
    runner.write_bytes(stub.encode())
    env_file = tmp_path / "env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=sekret-token\nOWNER_TELEGRAM_ID=1\n",
                        encoding="utf-8")
    env = dict(os.environ, TRACE_FILE=trace.as_posix(), OFFICE_RC=str(office_rc),
               REPLY_BODY=reply, OWNER_HOUR=f"{hour:02d}", OFFICE_GRACE_MIN=str(grace),
               SYSTEM_DOWN_MIN="30", ENV_FILE=env_file.as_posix(),
               STATE_DIR=(tmp_path / "state").as_posix())
    subprocess.run(["bash", runner.as_posix(), MONITOR.as_posix(), "--selftest-notify", *steps],
                   capture_output=True, text=True, env=env, timeout=120, check=True)
    out = []
    for to, event, text in _sent(trace):
        if to == "owner":
            assert "%0A" not in text and "<b>" not in text
        out.append(f"{to}:{event}")
    return out


def _sent(trace: Path) -> list[tuple[str, str, str]]:
    if not trace.exists():
        return []
    args = trace.read_text(encoding="utf-8").split("\0")[:-1]
    out = []
    for first, text in zip(args[::2], args[1::2], strict=True):
        if first == "owner":
            assert text.startswith("text=⚠️ Вера\n")
            out.append(("owner", "alert", text.removeprefix("text=")))
        else:
            source, _key, event, _send = first.split(":")
            assert source == "monitor" and len(first) <= 128
            out.append(("office", "ok" if event == "ok" else "alert", text))
    return out


def _ids(tmp_path: Path) -> list[str]:
    """message_id последнего прогона, только для офисных отправок."""
    args = (tmp_path / "trace").read_text(encoding="utf-8").split("\0")[:-1]
    return [first for first in args[::2] if first != "owner"]


def _texts(tmp_path: Path) -> list[str]:
    return [text for _, _, text in _sent(tmp_path / "trace")]


ALERT, OK, OWNER = "office:alert", "office:ok", "owner:alert"


def test_single_blink_says_nothing(tmp_path):
    """Одна упавшая проверка — ещё не авария (monitor_fail_streak=2)."""
    assert _run(tmp_path, ["fail", "ok"]) == []


def test_sustained_failure_alerts_once(tmp_path):
    assert _run(tmp_path, ["fail", "fail", "fail", "fail"]) == [ALERT]


def test_recovery_needs_a_streak_not_one_good_sample(tmp_path):
    """Ровно баг 02.09: авария мигает, и на каждый проблеск уходит «✅»."""
    steps = ["fail", "fail"] + ["ok", "fail", "fail"] * 3
    assert _run(tmp_path, steps) == [ALERT]


def test_recovery_is_announced_after_enough_calm(tmp_path):
    assert _run(tmp_path, ["fail", "fail", "ok", "ok", "ok"]) == [ALERT, OK]


def test_alert_can_fire_again_after_a_real_recovery(tmp_path):
    """Гашение не должно запирать монитор: новая авария обязана прозвучать."""
    steps = ["fail", "fail", "ok", "ok", "ok", "fail", "fail"]
    assert _run(tmp_path, steps) == [ALERT, OK, ALERT]


def test_disk_runway_and_usage_share_an_incident(tmp_path):
    # Short pressure spikes, then three sustained bad readings by either metric.
    steps = ["disk-85-9", "disk-84-8"] * 2 + ["disk-86-6", "disk-84-5", "disk-85-6"]
    steps += ["disk-84-8", "disk-85-7", "disk-82-8"] + ["disk-82-9"] * 6
    assert _run(tmp_path, steps) == [ALERT, OK]


def test_disk_severity_bypasses_reminders_and_recovers_once(tmp_path):
    steps = ["disk-86-5"] * 3 + ["disk-92-0", "disk-91-0", "disk-92-0", "disk-97-0", "disk-97-0"]
    steps += ["disk-88-4"] * 3 + ["disk-80-12"] * 6
    # предупреждение — Офису, критический уровень — владельцу
    assert _run(tmp_path, steps) == [ALERT, OWNER, OWNER, OK]


def test_disk_critical_immediate_even_after_a_recent_warning_recovery(tmp_path):
    steps = ["disk-85-8"] * 3 + ["disk-82-10"] * 6 + ["disk-86-8"] * 3 + ["disk-92-0"]
    assert _run(tmp_path, steps) == [ALERT, OK, OWNER]


def test_disk_legacy_files_have_one_recovery(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    for name in ("disk_warn", "disk_runway", "disk_critical"):
        (state / name).write_text("9999999999", encoding="ascii")
    assert _run(tmp_path, ["disk-81-11"] * 9) == [OK]


def test_migrations_wait_for_stable_status_and_notify_on_changed_issue(tmp_path):
    steps = ["drift-a"] * 2 + ["drift-"] + ["drift-a"] * 4 + ["drift-"] * 3
    steps += ["drift-a"] * 3 + ["drift-b"] * 3 + ["drift-a"] * 3 + ["drift-"] * 6
    assert _run(tmp_path, steps) == [ALERT, ALERT, OK]
    assert _texts(tmp_path) == [
        "Миграции расходятся с учётом: a",
        "Миграции расходятся с учётом: b",
        "✅ Восстановление: Учёт миграций сходится с репозиторием.",
    ]


def test_recurrent_migration_does_not_reset_the_reminder(tmp_path):
    steps = ["drift-a"] * 3 + ["drift-"] * 6 + ["drift-a"] * 3
    assert _run(tmp_path, steps) == [ALERT, OK]


def test_undelivered_migration_notice_is_retried_not_lost(tmp_path):
    assert _run(tmp_path, ["drift-a"] * 4, office_rc=1) == [ALERT] * 2
    assert _run(tmp_path, ["drift-a"] * 3) == [ALERT]  # доставлено, дальше пауза
    assert _run(tmp_path, ["drift-"] * 7, office_rc=1) == [OK] * 2
    assert _run(tmp_path, ["drift-"] * 2) == [OK]


@pytest.mark.parametrize("reply", ['{"ok":false}', ""])
def test_unconfirmed_owner_message_is_retried_until_confirmed(tmp_path, reply):
    step = "fail:gmail_reauth"
    assert _run(tmp_path, [step] * 4, reply=reply) == [OWNER] * 3  # по разу на проход
    assert not (tmp_path / "state" / "gmail_reauth").exists()
    assert _run(tmp_path, [step] * 3) == [OWNER]


def test_unconfirmed_recovery_keeps_the_incident_open(tmp_path):
    assert _run(tmp_path, ["fail", "fail"]) == [ALERT]
    _run(tmp_path, ["ok"] * 3, office_rc=1)
    assert (tmp_path / "state" / "selftest").exists()
    assert _run(tmp_path, ["ok"]) == [OK]
    assert not (tmp_path / "state" / "selftest").exists()


def test_token_stays_out_of_argv_and_log(tmp_path):
    _run(tmp_path, ["fail:gmail_reauth"] * 2, reply="")
    assert "sekret-token" in (tmp_path / "trace.stdin").read_text(encoding="utf-8")
    for name in ("trace.argv", "trace.log"):
        assert "sekret-token" not in (tmp_path / name).read_text(encoding="utf-8")


OWNER_KEYS = ["gmail_reauth", "disk_critical", "llm_cap_warn", "cert_expiring",
              "cert_expired", "system_down"]
TECH_KEYS = ["containers_down", "healthz_gateway", "https_dashboard", "disk_warn",
             "backup_manifest", "mem_critical", "swap_full", "oom_kill", "postgres_down",
             "gmail_stale", "telegram_silent", "triage_backlog", "broker_offline",
             "broker_not_configured", "containers_restarting", "something_new"]


def test_routing_table(tmp_path):
    assert _run(tmp_path, [f"fail:{k}" for k in OWNER_KEYS] * 2) == [OWNER] * len(OWNER_KEYS)
    tech = [f"fail:{k}" for k in TECH_KEYS if k != "disk_warn"]
    assert _run(tmp_path, tech * 2) == [ALERT] * len(tech)
    assert _run(tmp_path, ["ok:gmail_reauth"] * 3) == [OK]  # восстановления — в Офис


def test_office_outage_falls_back_to_one_owner_message(tmp_path):
    steps = ["fail:containers_down", "fail:postgres_down", "flush"]
    first = _run(tmp_path, steps * 3, office_rc=1, grace=0)
    assert first.count(OWNER) == 1
    assert "containers_down" in _texts(tmp_path)[first.index(OWNER)]
    assert "postgres_down" in _texts(tmp_path)[first.index(OWNER)]
    later = _run(tmp_path, ["fail:swap_full", "fail:swap_full", "flush"] * 2,
                 office_rc=1, grace=0)
    assert OWNER not in later  # тот же инцидент
    _run(tmp_path, ["ok:swap_full", "fail:containers_down", "fail:postgres_down", "flush"])
    assert not (tmp_path / "state" / "office_fallback").exists()
    again = _run(tmp_path, ["fail:oom_kill", "fail:oom_kill", "flush"], office_rc=1, grace=0)
    assert again.count(OWNER) == 1


def test_short_office_outage_does_not_reach_the_owner(tmp_path):
    assert OWNER not in _run(tmp_path, ["fail", "fail", "flush"] * 2, office_rc=1)


def test_unconfirmed_fallback_is_retried(tmp_path):
    steps = ["fail", "fail", "flush"]
    _run(tmp_path, steps, office_rc=1, grace=0, reply="")
    assert OWNER in _run(tmp_path, ["fail", "flush"], office_rc=1, grace=0)


@pytest.mark.parametrize("hour", [22, 0, 7])
def test_night_wakes_the_owner_only_for_outage_and_full_disk(tmp_path, hour):
    waiting = [f"fail:{k}" for k in OWNER_KEYS if k not in ("system_down", "disk_critical")]
    assert _run(tmp_path, waiting * 2, hour=hour) == []
    urgent = ["fail:system_down", "fail:disk_critical"]
    assert _run(tmp_path, urgent * 2, hour=hour) == [OWNER] * 2
    assert _run(tmp_path, ["fail", "fail", "flush"], office_rc=1, grace=0, hour=hour) == [ALERT]
    morning = _run(tmp_path, [*waiting, "fail", "flush"], office_rc=1, grace=0, hour=8)
    assert morning.count(OWNER) == len(waiting) + 1


def _outage(tmp_path: Path, passes: str, since_min: int = 31) -> None:
    """Подставить прошлое: начало сбоев и проходы за окно (x — не отвечала, . — отвечала)."""
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    now = int(time.time())
    (state / "system_down.since").write_bytes(f"{now - since_min * 60}\n".encode())
    lines = [f"{now - (len(passes) - i) * 300 + 60} {int(mark == 'x')}\n"
             for i, mark in enumerate(passes)]
    (state / "system_down.passes").write_bytes("".join(lines).encode())


def test_system_down_needs_to_last_without_recovering(tmp_path):
    assert _run(tmp_path, ["down", "down"]) == []
    since = tmp_path / "state" / "system_down.since"
    _outage(tmp_path, "xxxxx")
    assert _run(tmp_path, ["down", "down"]) == [OWNER]
    assert _run(tmp_path, ["up"] * 3) == [OK]
    assert not since.exists()
    assert _run(tmp_path, ["down"]) == []  # отсчёт заново


def test_blinking_outage_does_not_restart_the_countdown(tmp_path):
    since = tmp_path / "state" / "system_down.since"
    _outage(tmp_path, "xx.xx")
    started = since.read_bytes()
    assert _run(tmp_path, ["up", "down", "up", "up"]) == [OWNER]
    assert since.read_bytes() == started


def test_unaccepted_recovery_does_not_mute_the_next_outage(tmp_path):
    def outage() -> list[str]:
        _outage(tmp_path, "xxxxx")
        return _run(tmp_path, ["down"])

    assert outage() == [OWNER]
    assert _run(tmp_path, ["up"] * 3, office_rc=1) == [OK]  # Офис не принял
    assert outage() == [OWNER]


def test_second_incident_of_the_same_hour_gets_its_own_message_id(tmp_path):
    _run(tmp_path, ["fail"] * 2 + ["ok"] * 3 + ["fail"] * 2)
    first, recovered, second = _ids(tmp_path)
    assert first != second
    assert recovered.split(":")[3] == first.split(":")[3].split("-")[0]


def test_retry_of_one_send_keeps_its_message_id(tmp_path):
    _run(tmp_path, ["fail"] * 3, office_rc=1)
    attempts = _ids(tmp_path)
    _run(tmp_path, ["fail"])
    assert set(attempts) == set(_ids(tmp_path)) and len(attempts) == 2


@pytest.mark.parametrize("vanished", [[], ["ok:other"], ["disk-84-9"]])
def test_alert_that_stopped_being_raised_is_forgotten(tmp_path, vanished):
    """Ни alert, ни recover по ключу (диск между порогами, смена ключа) — не повод звать."""
    _run(tmp_path, ["disk-86-5"] * 3 + ["flush"], office_rc=1)
    assert OWNER not in _run(tmp_path, [*vanished, "flush"], office_rc=1, grace=0)
    assert not list((tmp_path / "state").glob("*.undelivered"))
    again = _run(tmp_path, ["fail", "fail", "flush"], office_rc=1, grace=0)
    assert again.count(OWNER) == 1  # запасной путь не заглох


def test_rare_single_failures_go_to_the_office_not_the_owner(tmp_path):
    _outage(tmp_path, "..x..", since_min=90)  # один сбой на три прохода, ночь
    assert _run(tmp_path, ["down"], hour=3) == [ALERT]
    assert "с перебоями: 2 неудачных проходов из 6" in _texts(tmp_path)[0]
    assert _run(tmp_path, ["up", "up", "down"], hour=3) == []
    assert _run(tmp_path, ["up"] * 3, hour=3) == [OK]
    assert not (tmp_path / "state" / "system_down.passes").exists()


def test_mostly_failing_system_reaches_the_owner(tmp_path):
    _outage(tmp_path, "x.x.x")
    assert _run(tmp_path, ["down"], hour=3) == [OWNER]


def test_too_few_passes_are_not_a_majority(tmp_path):
    _outage(tmp_path, "")
    assert _run(tmp_path, ["down"]) == []
    assert _run(tmp_path, ["down", "down"]) == [OWNER]


def test_downgraded_disk_incident_keeps_its_start_in_the_message_id(tmp_path):
    state = tmp_path / "state"
    _run(tmp_path, ["disk-93-0"])
    started = (state / "disk_critical.incident").read_bytes()
    _run(tmp_path, ["disk-88-4"] * 3)
    assert (state / "disk_warn.incident").read_bytes() == started
    assert _run(tmp_path, ["disk-80-12"] * 6) == [OK]
    assert _ids(tmp_path) == [f"monitor:disk_warn:ok:{started.decode().strip()}"]


@pytest.mark.parametrize("left", [None, b""])
def test_lost_incident_file_never_gives_a_constant_id(tmp_path, left):
    """Полный диск оставляет пустой файл; downgrade старой отметки — никакого."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "disk_warn").write_bytes(b"1700000000\n")
    if left is not None:
        (state / "disk_warn.incident").write_bytes(left)
    _run(tmp_path, ["disk-80-12"] * 6)
    assert _ids(tmp_path) == ["monitor:disk_warn:ok:1700000000"]
    (state / "selftest.incident").write_bytes(b"")
    _run(tmp_path, ["fail", "fail"])
    [first] = _ids(tmp_path)
    assert first.split(":")[3].split("-")[0]
    assert (state / "selftest.incident").read_bytes().strip()


def test_flapping_notice_waits_until_it_is_sent(tmp_path):
    """Офис лежит, а проходы уже удачные: запись не забывается и доходит до владельца."""
    _outage(tmp_path, "..x..", since_min=90)
    assert _run(tmp_path, ["down", "flush"], office_rc=1) == [ALERT]
    pending = tmp_path / "state" / "system_flapping.undelivered"
    assert OWNER in _run(tmp_path, ["up", "flush"], office_rc=1, grace=0)
    assert pending.exists()
    _run(tmp_path, ["up"] * 4 + ["flush"], office_rc=1)
    assert pending.exists()  # отсчёт сброшен, сообщение всё ещё не ушло в Офис
    assert _run(tmp_path, ["up", "flush"]) == [ALERT]
    assert not pending.exists()

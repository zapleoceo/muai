"""Основной проход монитора целиком, как его зовёт cron, на заглушках в PATH."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

MONITOR = Path(__file__).resolve().parents[2] / "scripts" / "vera3-monitor.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")

# Что «сломано», заглушки узнают по файлам-флагам в каталоге $STUB.
_STUBS = {
    "docker": r"""
args="$*"
case "$args" in
  "compose config"*) echo '{}' ;;
  "compose ps"*) [[ "${@: -1}" == bot-telegram && -f "$STUB/bot_down" ]] || echo id ;;
  *monitor_notice*)
      printf '%s\n' "office ${@: -2:1}" >> "$STUB/sent"
      [ ! -f "$STUB/bot_down" ] ;;
  *pg_isready*) [ ! -f "$STUB/pg_down" ] ;;
  *psql*)
      [ -f "$STUB/pg_down" ] && exit 2
      sql="${@: -1}"
      [[ -f "$STUB/sql_fails" && "$sql" != *app_control* && "$sql" != *schema_migrations* ]] && exit 1
      if [ -f "$STUB/garbage" ]; then
        case "$sql" in *app_control*|*"source='telegram'"*|*triage_status*|*usage_log*) echo oops ;; esac
        [[ "$sql" == *schema_migrations* ]] || exit 0
      fi
      case "${@: -1}" in
        *"to_regclass('public.schema_migrations')"*) echo t ;;
        *"needs_reauth"*"last_polled_at"*) ;;
        *"AND needs_reauth"*) [ -f "$STUB/reauth" ] && echo box@example.test ;;
        *"source='telegram'"*) echo 5 ;;
        *triage_status*) echo 0 ;;
        *usage_log*) if [ -f "$STUB/spend" ]; then cat "$STUB/spend"; else echo 0.00; fi ;;
      esac ;;
esac
""",
    "curl": r"""
case "$*" in
  *"-K -"*)
      cat > /dev/null
      printf '%s\n' "owner ${@: -1}" >> "$STUB/sent"
      if [ -f "$STUB/tg_refuses" ]; then echo '{"ok":false}'; else echo '{"ok":true}'; fi ;;
  *http_code*) printf 200 ;;
esac
""",
    "jq": "cat > /dev/null; printf 'gateway 1\\nbot-telegram 1\\n'",
    "df": r"""[ -f "$STUB/df_broken" ] && exit 1
printf 'H\n/dev/x 100000000 40000000 60000000 40%% /\n'""",
    "journalctl": ":",
    "logger": ":",
}


class Box:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.stub = tmp / "stub"
        self.state = tmp / "state"
        for directory in (self.stub, self.state, tmp / "migrations"):
            directory.mkdir()
        for name, body in _STUBS.items():
            path = self.stub / name
            path.write_bytes(f"#!/bin/bash\n{body}\n".encode())
            path.chmod(0o755)
        (tmp / "env").write_bytes(b"TELEGRAM_BOT_TOKEN=t\nOWNER_TELEGRAM_ID=1\n"
                                  b"BROKER_URL=http://broker.test\n")
        (tmp / "meminfo").write_bytes(b"MemTotal: 100\nMemAvailable: 80\n"
                                      b"SwapTotal: 100\nSwapFree: 100\n")
        self.env = dict(
            os.environ, STUB=self.stub.as_posix(), STATE_DIR=self.state.as_posix(),
            ENV_FILE=(tmp / "env").as_posix(), COMPOSE_DIR=tmp.as_posix(),
            MEMINFO=(tmp / "meminfo").as_posix(), BACKUP_ROOT=(tmp / "none").as_posix(),
            MIGRATIONS_DIR=(tmp / "migrations").as_posix(), OWNER_HOUR="12",
            OFFICE_GRACE_MIN="0")

    def seed(self, name: str, value: object) -> None:
        (self.state / name).write_bytes(f"{value}\n".encode())

    def flag(self, name: str, on: bool = True) -> None:
        if on:
            (self.stub / name).touch()
        else:
            (self.stub / name).unlink()

    def run(self) -> str:
        """Один проход cron; вернуть всё, что монитор пытался отправить."""
        sent = self.stub / "sent"
        sent.unlink(missing_ok=True)
        launch = ('PATH="$(cd "$STUB" && pwd):$PATH"; export PATH; '
                  '[[ "$(command -v curl)" == *stub/curl ]] || exit 97; exec bash "$0"')
        done = subprocess.run(["bash", "-c", launch, MONITOR.as_posix()], env=self.env,
                              capture_output=True, text=True, encoding="utf-8",
                              timeout=120, check=False)
        assert done.returncode == 0, done.stderr
        for sign in ("syntax error", "unbound", "awk:", "integer", "operand", "command not found"):
            assert sign not in done.stderr, done.stderr
        return sent.read_text(encoding="utf-8") if sent.exists() else ""


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def test_healthy_stack_says_nothing(box: Box) -> None:
    assert box.run() == ""


def test_postgres_down(box: Box) -> None:
    box.flag("pg_down")
    box.seed("postgres_down.streak", 1)
    now = int(time.time())
    box.seed("system_down.since", now - 31 * 60)
    box.seed("system_down.passes", f"{now - 600} 1\n{now - 300} 1")
    box.seed("gmail_reauth", 1)  # открытый инцидент, который без базы не проверить
    sent = box.run()
    assert "office monitor:postgres_down:alert:" in sent
    assert "owner text=⚠️ Вера\nВера не работает" in sent
    assert sent.count("owner ") == 1
    assert "gmail" not in sent and "telegram_silent" not in sent
    assert (box.state / "gmail_reauth").exists()


def test_bot_down_reaches_the_owner_once(box: Box) -> None:
    box.flag("bot_down")
    box.seed("containers_down.streak", 1)
    sent = box.run()
    assert "office monitor:containers_down:alert:" in sent
    assert "Офис не принимает" in sent and "bot-telegram: живых контейнеров 0 из 1" in sent
    assert "Офис не принимает" not in box.run()


def test_refused_telegram_message_is_sent_again(box: Box) -> None:
    box.flag("reauth")
    box.flag("tg_refuses")
    box.seed("gmail_reauth.streak", 1)
    assert "box@example.test" in box.run()
    assert not (box.state / "gmail_reauth").exists()
    box.flag("tg_refuses", on=False)
    assert "box@example.test" in box.run()
    assert (box.state / "gmail_reauth").exists()
    assert box.run() == ""


@pytest.mark.parametrize("cap", [None, "", "2.0", '"2.0"\r'])
def test_spend_is_judged_with_or_without_a_cap_in_env(box: Box, cap: str | None) -> None:
    """На Linux пустой лимит ронял awk, и расход молча считался нормой."""
    if cap is not None:
        with (box.tmp / "env").open("ab") as env_file:
            env_file.write(f"VERA_DAILY_GLOBAL_CAP_USD={cap}\n".encode())
    (box.stub / "spend").write_bytes(b"1.90\n")
    box.seed("llm_cap_warn.streak", 1)
    assert "из лимита $2.0." in box.run()


def test_unreadable_values_are_reported_and_close_nothing(box: Box) -> None:
    box.flag("garbage")
    box.flag("df_broken")
    (box.tmp / "meminfo").write_bytes(b"")
    with (box.tmp / "env").open("ab") as env_file:
        env_file.write(b"VERA_DAILY_GLOBAL_CAP_USD=two\n")
    names = ("disk", "memory", "swap", "telegram", "backlog", "llm")
    for name in names:
        box.seed(f"check_{name}.streak", 1)
    for incident in ("disk_critical", "mem_critical", "telegram_silent", "llm_cap_warn"):
        box.seed(incident, 1)
        box.seed(f"{incident}.ok", 5)
    sent = box.run()
    for name in names:
        assert f"office monitor:check_{name}:alert:" in sent
    assert "owner " not in sent and ":ok:" not in sent
    assert (box.state / "disk_critical").exists() and (box.state / "llm_cap_warn").exists()


def test_failed_query_is_not_an_empty_answer(box: Box) -> None:
    box.flag("sql_fails")
    for name in ("gmail_poll", "gmail_auth", "telegram", "backlog", "llm"):
        box.seed(f"check_{name}.streak", 1)
    box.seed("gmail_reauth", 1)
    box.seed("gmail_reauth.ok", 5)
    sent = box.run()
    assert sent.count("office monitor:check_") == 5
    assert (box.state / "gmail_reauth").exists()

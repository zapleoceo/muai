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
      case "${@: -1}" in
        *"to_regclass('public.schema_migrations')"*) echo t ;;
        *"needs_reauth"*"last_polled_at"*) ;;
        *"AND needs_reauth"*) [ -f "$STUB/reauth" ] && echo box@example.test ;;
        *"source='telegram'"*) echo 5 ;;
        *"triage_status"*|*usage_log*) echo 0 ;;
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
    "df": r"""printf 'H\n/dev/x 100000000 40000000 60000000 40%% /\n'""",
    "journalctl": ":",
    "logger": ":",
}


class Box:
    def __init__(self, tmp: Path) -> None:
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
        assert "syntax error" not in done.stderr and "unbound" not in done.stderr, done.stderr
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

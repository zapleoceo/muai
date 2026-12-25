"""Проба очереди знаний убирает за собой при любом сбое, а несделанную уборку не выдаёт за успех."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "knowledge_trial.sh"
#: Часы пробы: их двигает только `sleep`, поэтому проверок всегда поровну, а ждать не нужно.
CLOCK = {"date": '[ "$*" = +%s ] && exec cat "$WORLD/now"; exec /bin/date "$@"',
         "sleep": 'echo $(( $(cat "$WORLD/now") + $1 )) > "$WORLD/now"'}
pytestmark = pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock")
STATS = ("потеряно записей журнала: 0\nотозвано, но не замечено: 0, триггеры: включены\n"
         "таблицы на диске: 5 МБ\n")
DOCKER = r"""#!/usr/bin/env bash
R=$WORLD/replicas; fail(){ [ -e "$WORLD/fail-$1" ]; }
case "$*" in
  "ps -a"*) fail ps && exit 1; ls "$R";;
  "compose config"*) printf '      replicas: 2\n';;
  "ps "*) echo vera3-postgres; ls "$R";;
  inspect*) [ -e "$R/${!#}" ] || exit 1; printf 'true healthy\nKNOWLEDGE_QUEUE=%s\n' "$(cat "$R/${!#}")";;
  *shadow.yml\ up*) fail shadow && exit 1
    for f in "$R"/*; do echo shadow > "$f"; done; ! fail lose || mv "$R/t-2" "$WORLD/lost";;
  "compose up"*) [ ! -e "$WORLD/lost" ] || mv "$WORLD/lost" "$R/t-2"
    for f in "$R"/*; do fail off && [ "$f" = "$R/t-2" ] || echo off > "$f"; done;;
  "compose run"*) fail stats && exit 1; cat "$WORLD/stats";;
  stats*) cat "$WORLD/memory";;
  logs*) fail logs && exit 1; cat "$WORLD/log";;
  *psql*) sql=$(cat); case "$sql" in
    *"DROP TABLE"*) fail rollback && exit 3; echo 0 > "$WORLD/left";;
    *pg_trigger*) fail sql || cat "$WORLD/left";;
    *baseline-probe*) cat "$WORLD/p95";;
    *pg_stat_activity*) cat "$WORLD/age";;
    *to_regclass*) fail regclass && exit 1; [ "$(cat "$WORLD/left")" = 0 ] && echo f || echo t;;
    *"from knowledge_facts"*) cat "$WORLD/facts";;
    *"from knowledge_changes"*) echo "3|1";;
  esac;;
esac
"""


class World:
    def __init__(self, base: Path) -> None:
        self.base, self.state, self.cron, self.lock = base, base / "state", base / "cron", base / "deploy.lock"
        root = base / "root"
        for folder in ("bin", "replicas", "root/scripts", "root/infra/migrations/rollback"):
            (base / folder).mkdir(parents=True)
        for name, text in {"left": "0", "p95": "2.10", "age": "0.2", "facts": "0", "log": "", "now": "1800000000",
                           "memory": "80MiB / 256MiB", "stats": STATS}.items():
            self.put(name, text)
        for name in ("t-1", "t-2"):
            self.put(f"replicas/{name}", "off")
        self.put("root/infra/.env", "TELEGRAM_BOT_TOKEN=x\nOWNER_TELEGRAM_ID=1\n")
        self.put("root/infra/migrations/rollback/129_knowledge_queue.down.sql", "DROP TABLE x;")
        self.put("root/scripts/apply_migration.sh", 'echo 9 > "$WORLD/left"; [ ! -e "$WORLD/fail-migration" ]')
        for name, text in {"docker": DOCKER, "df": "echo Avail; echo 16G",
                           "curl": 'echo call >> "$WORLD/alarms"', **CLOCK}.items():
            self.put(f"bin/{name}", text if text.startswith("#!") else f"#!/usr/bin/env bash\n{text}\n")
            (base / "bin" / name).chmod(0o755)
        self.env = {**os.environ, "PATH": f"{base / 'bin'}:{os.environ['PATH']}", "WORLD": str(base),
                    "ROOT": str(root), "STATE": str(self.state), "CRON": str(self.cron),
                    "DEPLOY_LOCK": str(self.lock), "TRIAL_S": "3", "CHECK_S": "1", "FULL_EVERY": "1",
                    "PAUSE_S": "0", "LOCK_WAIT_S": "0"}

    def put(self, name: str, text: str) -> None:
        (self.base / name).write_text(f"{text}\n", encoding="utf-8")

    def read(self, name: str) -> str:
        return (self.base / name).read_text(encoding="utf-8").strip()

    def run(self, command: str = "start") -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(SCRIPT), command], env=self.env, text=True, encoding="utf-8",
                              capture_output=True, timeout=60)

    def begin(self) -> subprocess.Popen[bytes]:
        """Живая проба: за ней наблюдают со стороны, поэтому часы настоящие."""
        for name in CLOCK:
            (self.base / "bin" / name).unlink()
        self.env["TRIAL_S"] = "50"
        process = subprocess.Popen(["bash", str(SCRIPT), "start"], env=self.env, stdout=subprocess.DEVNULL)
        assert self.wait(lambda: self.modes() == ["shadow", "shadow"])
        return process

    @staticmethod
    def wait(done) -> bool:
        for _ in range(100):
            if done():
                return True
            time.sleep(0.1)
        return False

    def modes(self) -> list[str]:
        return [path.read_text().strip() for path in sorted((self.base / "replicas").iterdir())]

    def clean(self) -> bool:
        return (self.modes() == ["off", "off"] and self.read("left") == "0" and not self.cron.exists()
                and not (self.state / "owned").exists())

    def guarded(self) -> bool:
        self.run("guard")
        return self.clean()


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_a_quiet_trial_ends_clean_and_leaves_env_alone(world: World) -> None:
    before = world.read("root/infra/.env")
    result = world.run()
    assert result.returncode == 0, result.stdout + result.stderr
    assert world.clean() and world.read("root/infra/.env") == before
    assert "тень включена" in result.stdout and "p95 2.10" in result.stdout


@pytest.mark.parametrize(("name", "text"), [
    ("memory", ""), ("memory", "201MiB / 256MiB"), ("age", ""), ("age", "3.5"), ("stats", ""), ("fail-stats", ""),
    ("stats", STATS.replace("журнала: 0", "журнала: 7")), ("stats", STATS.replace("включены", "НЕ РАБОТАЮТ")),
    ("stats", STATS.replace("5 МБ", "151 МБ")), ("fail-logs", ""), ("log", "knowledge-queue: проход не удался"),
    ("log", 'relation "knowledge_changes" does not exist'), ("fail-migration", ""), ("fail-shadow", ""),
    ("fail-lose", ""),
])
def test_a_breach_or_a_missing_measure_stops_and_cleans(world: World, name: str, text: str) -> None:
    world.put(name, text)
    result = world.run()
    assert result.returncode == 3, result.stdout + result.stderr
    assert world.clean()


def test_the_pass_is_found_by_the_lock_the_queue_takes() -> None:
    from vera_shared.knowledge.intake_repo import INTAKE_LOCK_KEY

    assert f"l.objid={INTAKE_LOCK_KEY} " in SCRIPT.read_text(encoding="utf-8")


def test_a_failure_of_another_loop_is_not_a_queue_failure(world: World) -> None:
    world.put("log", "ERROR brain_triage.links_loop: event-links: проход не удался")
    assert world.run().returncode == 0


def test_a_worker_left_in_shadow_blocks_the_rollback_until_the_guard_gets_it_off(world: World) -> None:
    world.put("fail-off", "")
    assert world.run().returncode == 1
    assert world.modes() == ["off", "shadow"] and world.read("left") == "9"
    assert not world.guarded() and world.cron.exists()
    assert world.read("alarms") == "call", "тревога одна, а не каждую минуту"
    (world.base / "fail-off").unlink()
    assert world.guarded()


@pytest.mark.parametrize("fault", ["fail-rollback", "facts"])
def test_a_failed_rollback_is_not_a_success(world: World, fault: str) -> None:
    world.put(fault, "4")
    assert world.run().returncode == 1
    assert world.modes() == ["off", "off"] and world.read("left") == "9" and world.cron.exists()
    world.put("facts", "0")
    (world.base / "fail-rollback").unlink(missing_ok=True)
    assert world.guarded()


def test_silence_about_facts_does_not_allow_the_rollback(world: World) -> None:
    world.put("fail-regclass", "")
    world.put("facts", "4")
    assert world.run().returncode == 1 and world.read("left") == "9"
    (world.base / "fail-regclass").unlink()
    assert not world.guarded() and world.read("left") == "9", "факты есть, откат их сотрёт"
    world.put("facts", "0")
    assert world.guarded()


def test_a_copy_missing_before_the_start_is_noticed(world: World) -> None:
    (world.base / "replicas/t-2").unlink()
    assert world.run().returncode == 1
    assert world.read("left") == "0" and not world.cron.exists()


def test_losing_the_list_of_copies_stops_the_trial_and_keeps_the_guard(world: World) -> None:
    process = world.begin()
    world.put("fail-ps", "")
    assert process.wait(30) == 1
    assert world.read("left") == "9" and world.cron.exists()
    (world.base / "fail-ps").unlink()
    assert world.guarded()


@pytest.mark.parametrize("fault", ["left", "fail-sql", "replicas/t-2"])
def test_it_does_not_start_over_something_foreign(world: World, fault: str) -> None:
    world.put(fault, "shadow" if "/" in fault else "9")
    left, modes = world.read("left"), world.modes()
    assert world.run().returncode == 1
    assert (world.read("left"), world.modes()) == (left, modes) and not world.cron.exists()


def test_a_running_release_and_the_trial_exclude_each_other(world: World) -> None:
    with subprocess.Popen(["flock", str(world.lock), "sleep", "30"]) as release:
        assert world.wait(lambda: subprocess.run(["flock", "-n", str(world.lock), "true"]).returncode == 1)
        assert world.run().returncode == 1 and world.read("left") == "0"
        release.kill()
    subprocess.run(["pkill", "-f", "^sleep 30$"], check=False)
    process = world.begin()
    assert subprocess.run(["flock", "-n", str(world.lock), "true"]).returncode == 1
    process.send_signal(signal.SIGTERM)
    assert process.wait(30) == 3 and world.clean()


def test_the_guard_waits_for_a_live_trial_and_cleans_after_a_killed_one(world: World) -> None:
    process = world.begin()
    assert world.run("guard").returncode == 0 and world.modes() == ["shadow", "shadow"]
    process.kill()
    process.wait()
    assert world.wait(world.guarded)


def test_the_guard_ends_a_trial_past_its_deadline(world: World) -> None:
    process = world.begin()
    (world.state / "deadline").write_text("1")
    assert world.wait(world.guarded)
    assert process.wait(5) == -signal.SIGKILL

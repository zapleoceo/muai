"""Выкладка целиком: порядок шагов, остановка до подмены контейнеров и возврат прошлой версии."""
from __future__ import annotations

import os
import shutil
import subprocess
import time

import pytest
from deploy_stack_kit import Stack

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


@pytest.fixture
def stack(tmp_path):
    return Stack(tmp_path)


def _untouched(stack: Stack) -> None:
    """Работает v1, и любой `compose up` руками поднимет её же."""
    assert not [call for call in stack.get("calls") if call.startswith("compose up")]
    assert (stack.running(), stack.latest(), stack.tree()) == ({"img-v1"}, {"img-v1"}, "v1")
    assert stack.ref("deployed") == stack.first


def test_migrations_run_after_the_pull_and_before_new_containers(stack):
    second = stack.commit("v2", {"003_b": "SELECT 3;", "002_a": "SELECT 2;"})
    done = stack.deploy(second)
    assert done.returncode == 0, done.stdout + done.stderr
    assert stack.get("ledger") == ["001_base", "002_a", "003_b"]
    calls = stack.get("calls")
    pull = next(i for i, call in enumerate(calls) if call.startswith("pull "))
    applied = next(i for i, call in enumerate(calls) if "INSERT INTO schema_migrations" in call)
    up = next(i for i, call in enumerate(calls) if call.startswith("compose up"))
    assert pull < applied < up
    assert stack.get("sql")[0].startswith("containers: img-v1 sql: SET lock_timeout = '5s'")
    assert (stack.running(), stack.tree()) == ({"img-v2"}, "v2")
    assert (stack.ref("deployed"), stack.ref("previous")) == (second, stack.first)
    assert stack.rollback_tags() == {stack.first}


@pytest.mark.parametrize(("sql", "said"), [
    ("DROP TABLE users;", "destructive-ok: drop table users"),
    ("SELECT BOOM;", "не накатилась"),
])
def test_bad_migration_stops_before_the_swap(stack, sql, said):
    done = stack.deploy(stack.commit("v2", {"002_bad": sql}))
    assert done.returncode == 22, done.stdout + done.stderr
    assert said in done.stdout
    assert "работает прошлая версия" in done.stdout
    assert stack.get("ledger") == ["001_base"]
    _untouched(stack)


def test_unreadable_ledger_stops_before_the_swap(stack):
    stack.set("fail_db", "")
    done = stack.deploy(stack.commit("v2"))
    assert done.returncode == 24
    assert "учёт миграций не читается" in done.stdout
    _untouched(stack)


@pytest.mark.parametrize("step", ["login", "pull"])
def test_failed_download_stops_before_the_swap(stack, step):
    stack.set(f"fail_{step}", "")
    done = stack.deploy(stack.commit("v2", {"002_a": "SELECT 2;"}), token="job-token\n")
    assert done.returncode == 24
    assert "образы не скачались" in done.stdout
    assert stack.get("ledger") == ["001_base"]
    _untouched(stack)


@pytest.mark.parametrize("fault", ["broken", "fail_up"])
def test_unhealthy_release_returns_the_previous_one(stack, fault):
    stack.set(fault, "img-v2")
    done = stack.deploy(stack.commit("v2", {"002_a": "SELECT 2;"}))
    assert done.returncode == 12, done.stdout + done.stderr
    assert "Возвращена прошлая версия" in done.stdout
    assert "deployed-sha" not in done.stdout
    assert (stack.running(), stack.latest(), stack.tree()) == ({"img-v1"}, {"img-v1"}, "v1")
    assert stack.get("ledger") == ["001_base", "002_a"]   # миграции назад не катятся
    assert stack.ref("deployed") == stack.first

    fixed = stack.commit("v3")
    (stack.state / fault).write_bytes(b"")
    (stack.state / "fail_up").unlink(missing_ok=True)
    again = stack.deploy(fixed)
    assert again.returncode == 0, again.stdout + again.stderr
    assert stack.ref("previous") == stack.first


def test_lost_client_does_not_cancel_the_return(stack):
    """SSH оборвался после начала подмены: сломанная версия всё равно снята, код сохранён."""
    stack.set("broken", "img-v2")
    assert stack.deploy_and_lose_client(stack.commit("v2")) == 12
    assert (stack.running(), stack.tree(), stack.ref("deployed")) == ({"img-v1"}, "v1", stack.first)
    log = next((stack.state / "logs").glob("deploy-*.log")).read_text(encoding="utf-8")
    assert "Возвращена прошлая версия" in log


def test_lost_client_does_not_spoil_a_good_release(stack):
    second = stack.commit("v2")
    stack.deploy_and_lose_client(second)
    assert (stack.running(), stack.ref("deployed"), stack.ref("previous")) == ({"img-v2"}, second, stack.first)
    assert not (stack.checkout / ".git/vera3-deploy-dirty").exists()


def test_hang_up_signal_is_ignored(stack):
    stack.set("fail_hang_up", "")
    assert stack.deploy(stack.commit("v2")).returncode == 0
    assert stack.running() == {"img-v2"}


def test_release_pulls_ready_images_and_leaves_no_registry_access(stack):
    second = stack.commit("v2")
    done = stack.deploy(second, token="job-token\n")
    assert done.returncode == 0, done.stdout + done.stderr
    calls = stack.get("calls")
    # Обе службы стенда на одном образе: он скачан один раз, чужой postgres не тронут.
    assert [c for c in calls if c.startswith("pull ")] == [f"pull --quiet ghcr.io/zapleoceo/muai:gateway-{second}"]
    assert not [c for c in calls if "build" in c.split()[:2]]
    assert stack.get("token") == ["job-token"]
    [config] = stack.get("docker_config")
    assert subprocess.run(["bash", "-c", f"test -e '{config}'"]).returncode != 0
    assert "job-token" not in done.stdout + done.stderr + "".join(calls)
    assert not list((stack.state / "pulled").iterdir())


def test_a_broken_connection_does_not_stop_the_download(stack):
    stack.set("fail_pull_once", "")
    done = stack.deploy(stack.commit("v2"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert len([call for call in stack.get("calls") if call.startswith("pull ")]) == 2
    assert stack.running() == {"img-v2"}


def test_low_disk_stops_before_the_build(stack):
    stack.set("free", str(3 * 1024**3))
    done = stack.deploy(stack.commit("v2", {"002_a": "SELECT 2;"}))
    assert done.returncode == 24, done.stdout + done.stderr
    assert "свободно 3 ГБ, для сборки нужно 9" in done.stdout
    assert "image prune -f" in stack.get("calls")
    assert not [call for call in stack.get("calls") if call.startswith("pull ")]
    _untouched(stack)


def test_rollback_says_when_the_healthy_version_already_runs(stack):
    second = stack.commit("v2")
    assert stack.deploy(second).returncode == 0
    stack.set("broken", "img-v3")
    assert stack.deploy(stack.commit("v3")).returncode == 12
    ups = len([call for call in stack.get("calls") if call.startswith("compose up")])
    for _ in range(2):   # повтор не уводит дальше
        done = stack.rollback()
        assert done.returncode == 20, done.stdout + done.stderr
        assert "НИЧЕГО НЕ ИЗМЕНЕНО" in done.stdout
    assert len([call for call in stack.get("calls") if call.startswith("compose up")]) == ups
    assert stack.rollback("--previous").returncode == 0
    assert (stack.running(), stack.ref("deployed")) == ({"img-v1"}, stack.first)
    assert stack.rollback("--wrong").returncode == 2


def test_failed_return_asks_for_a_person(stack):
    stack.set("broken", "img-v2")
    stack.set("fail_restore", "")
    done = stack.deploy(stack.commit("v2"))
    assert done.returncode == 21
    assert "нужен человек" in done.stdout


def test_unconfirmed_stack_is_not_saved_as_a_healthy_version(stack):
    """Флаг сорванной выкладки: контейнеры могут быть сломанными, снимок с них не делаем."""
    (stack.checkout / ".git/vera3-deploy-dirty").touch()
    stack.set("broken", "img-v2")
    done = stack.deploy(stack.commit("v2"))
    assert done.returncode == 12
    assert "вернуться не на что" in done.stdout
    assert stack.rollback_tags() == set()


def test_verify_only_fails_on_a_missing_migration_but_not_on_an_unknown_one(stack):
    stack.set("ledger", "001_base\n009_from_newer_code")
    done = stack.verify_only()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "ВНИМАНИЕ" in done.stdout
    stack.set("ledger", "000_other")
    done = stack.verify_only()
    assert done.returncode == 12
    assert "схема базы отстаёт" in done.stdout


def test_rollback_command_returns_the_previous_release(stack):
    second, third = stack.commit("v2", {"002_a": "SELECT 2;"}), None
    assert stack.deploy(second).returncode == 0
    third = stack.commit("v3")
    assert stack.deploy(third).returncode == 0
    assert stack.rollback_tags() == {stack.first, second}   # две копии

    done = stack.rollback()
    assert done.returncode == 0, done.stdout + done.stderr
    assert (stack.running(), stack.tree(), stack.ref("deployed")) == ({"img-v2"}, "v2", second)
    assert not (stack.checkout / ".git/vera3-deploy-dirty").exists()

    assert stack.rollback().returncode == 19   # дальше сохранённых версий нет
    assert stack.running() == {"img-v2"}

    fourth = stack.commit("v4")   # входной скрипт принимает следующий коммит после отката
    assert stack.deploy(fourth).returncode == 0
    assert (stack.ref("deployed"), stack.ref("previous")) == (fourth, second)


def test_the_version_left_by_a_rollback_can_be_returned(stack):
    shas = _two_releases(stack)
    assert stack.rollback().returncode == 0
    assert stack.rollback_tags() - {stack.ref("deployed")} == {shas[0], shas[2]}   # две копии, не больше

    done = stack.rollback(shas[2])
    assert done.returncode == 0, done.stdout + done.stderr
    assert (stack.running(), stack.tree(), stack.ref("deployed")) == ({"img-v3"}, "v3", shas[2])

    assert stack.deploy(stack.commit("v4")).returncode == 0
    assert (stack.ref("previous"), len(stack.rollback_tags())) == (shas[2], 2)


def test_two_copies_are_kept_and_the_older_one_can_be_restored(stack):
    shas = [stack.first]
    for version in ("v2", "v3", "v4"):
        shas.append(stack.commit(version))
        assert stack.deploy(shas[-1]).returncode == 0
    assert stack.rollback_tags() == {shas[1], shas[2]}
    assert stack.rollback("--list").stdout.split() == [shas[2], shas[1]]

    done = stack.rollback(shas[1])   # на два выпуска назад
    assert done.returncode == 0, done.stdout + done.stderr
    assert (stack.running(), stack.tree(), stack.ref("deployed"), stack.ref("previous")) == (
        {"img-v2"}, "v2", shas[1], "")


@pytest.mark.parametrize("keep", ["two", "0"])
def test_a_bad_number_removes_no_rollback_copy(stack, keep):
    second = stack.commit("v2")
    assert stack.deploy(second).returncode == 0
    third = stack.commit("v3")
    done = stack.deploy(third, IMAGE_ROLLBACK_KEEP=keep)
    assert done.returncode == 0, done.stdout + done.stderr
    assert stack.rollback_tags() == {stack.first, second}
    assert "старые копии не сняты" in done.stdout


def _two_releases(stack: Stack) -> list[str]:
    shas = [stack.first]
    for version in ("v2", "v3"):
        shas.append(stack.commit(version))
        assert stack.deploy(shas[-1]).returncode == 0
    return shas


def _manifests(stack: Stack) -> set[str]:
    return {path.name for path in (stack.checkout / ".git/vera3-images").iterdir() if path.suffix != ".drop"}


def test_a_failed_inventory_removes_nothing(stack):
    shas = _two_releases(stack)
    stack.set("fail_images", "")
    done = stack.deploy(stack.commit("v4"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "список откатных копий не получен" in done.stdout
    assert stack.rollback_tags() == set(shas)
    assert _manifests(stack) == set(shas)


def test_a_failed_removal_keeps_the_manifest_for_the_next_pass(stack):
    shas = _two_releases(stack)
    stack.set("fail_rmi", "")
    shas.append(stack.commit("v4"))
    done = stack.deploy(shas[-1])
    assert done.returncode == 0, done.stdout + done.stderr
    assert "не снят" in done.stdout
    assert stack.rollback_tags() == _manifests(stack) == set(shas[:3])

    (stack.state / "fail_rmi").unlink()
    shas.append(stack.commit("v5"))
    assert stack.deploy(shas[-1]).returncode == 0
    assert stack.rollback_tags() == _manifests(stack) == set(shas[2:4])


def test_an_incomplete_previous_copy_stops_the_cleanup(stack):
    shas = _two_releases(stack)
    (stack.checkout / ".git/vera3-deploy-dirty").touch()   # снимок v3 не будет сделан
    shas.append(stack.commit("v4"))
    done = stack.deploy(shas[-1])
    assert done.returncode == 0, done.stdout + done.stderr
    assert "неполна" in done.stdout
    assert stack.rollback_tags() == set(shas[:2])


def test_only_known_manifests_of_compose_services_are_cleaned(stack):
    shas = _two_releases(stack)
    stray = "0" * 40
    (stack.state / f"tags/vera3-gateway@rollback-{stray}").write_bytes(b"img-x\n")
    manifest = stack.checkout / f".git/vera3-images/{stack.first}"
    before = manifest.stat()
    manifest.write_bytes(manifest.read_bytes() + b"vera3-retired\n")
    os.utime(manifest, ns=(before.st_atime_ns, before.st_mtime_ns))   # порядок версий по mtime
    (stack.state / f"tags/vera3-retired@rollback-{stack.first}").write_bytes(b"img-v1\n")
    shas.append(stack.commit("v4"))
    assert stack.deploy(shas[-1]).returncode == 0
    left = {path.name for path in (stack.state / "tags").glob("*@rollback-*")}
    assert f"vera3-gateway@rollback-{stray}" in left
    assert f"vera3-retired@rollback-{stack.first}" in left
    assert f"vera3-gateway@rollback-{stack.first}" not in left


def test_interrupted_rollback_can_be_repeated(stack):
    second = stack.commit("v2")
    assert stack.deploy(second).returncode == 0
    stack.set("fail_restore", "")
    assert stack.rollback().returncode == 12
    assert (stack.checkout / ".git/vera3-deploy-dirty").exists()
    (stack.state / "fail_restore").unlink()
    done = stack.rollback()
    assert done.returncode == 0, done.stdout + done.stderr
    assert (stack.running(), stack.ref("deployed")) == ({"img-v1"}, stack.first)


def test_rollback_does_not_run_over_a_deploy(stack):
    assert stack.deploy(stack.commit("v2")).returncode == 0
    assert stack.rollback(TEST_LOCK_BUSY="1").returncode == 15
    assert stack.running() == {"img-v2"}


EXPIRES = {"002_later": "-- deferred-until: 2026-12-26\nSELECT 2;"}


def test_rollback_is_accepted_after_a_deferral_expired(stack):
    """Отсрочка истекла между выкладкой и откатом: старая версия и раньше работала без этой миграции."""
    second = stack.commit("v2", EXPIRES)
    assert stack.deploy(second).returncode == 0
    assert stack.deploy(stack.commit("v3")).returncode == 0
    assert stack.rollback(TODAY="2026-12-25").returncode == 0
    (stack.checkout / ".git/vera3-deploy-dirty").touch()
    again = stack.rollback(TODAY="2026-12-27")   # та же версия уже работает
    assert again.returncode == 20, again.stdout + again.stderr
    assert "отсрочка 002_later истекла" in again.stdout

    assert stack.deploy(stack.commit("v4")).returncode == 0
    done = stack.rollback(TODAY="2026-12-27")
    assert done.returncode == 0, done.stdout + done.stderr
    assert (stack.running(), stack.ref("deployed")) == ({"img-v2"}, second)
    assert stack.get("ledger") == ["001_base"]
    assert stack.verify_only(TODAY="2026-12-27").returncode == 12   # вне отката это по-прежнему расхождение


def test_deploy_removes_only_its_own_old_logs(stack):
    logs = stack.state / "logs"
    logs.mkdir()
    old = ("deploy-20261101-101010-7.log", "rollback-20261101-101010-7.log", "gateway-20261101-101010-7.log",
           "pre-migration-backup-20261101-101010-7.log", "migration-002_a-20261101-101010-7.log")
    kept = ("notes.log", "deploy-20261101-101010-7.log.bak", "other-20261101-101010-7.log", "deploy-20261201-101010-7.log")
    for name in old + kept:
        (logs / name).write_bytes(b"x")
        days = 29 if "20261201" in name else 32
        os.utime(logs / name, (time.time() - days * 86400,) * 2)
    assert stack.deploy(stack.commit("v2")).returncode == 0
    left = {path.name for path in logs.iterdir()}
    assert not left & set(old)
    assert left >= set(kept)


def test_hung_docker_is_stopped_at_the_deadline(stack):
    """Без срока зависший docker держал бы замок выкладки вечно."""
    second = stack.commit("v2")
    stack.set("fail_hang", "")
    done = stack.deploy(second, DEPLOY_DEADLINE_S="8", DEPLOY_KILL_GRACE_S="1")
    assert done.returncode == 23, done.stdout + done.stderr
    assert "не уложилась в 8с" in done.stdout
    assert "РАБОТА ПРЕРВАНА" in done.stdout
    [hung] = stack.get("hung")
    assert subprocess.run(["bash", "-c", f"kill -0 {hung}"], capture_output=True).returncode != 0
    assert (stack.running(), stack.ref("deployed")) == ({"img-v1"}, stack.first)
    (stack.state / "fail_hang").unlink()
    assert stack.deploy(second).returncode == 0   # следующая выкладка проходит
    assert stack.running() == {"img-v2"}

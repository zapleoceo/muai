"""Выкладка целиком: порядок шагов, остановка до подмены контейнеров и возврат прошлой версии."""
from __future__ import annotations

import shutil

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


def test_migrations_run_after_build_and_before_new_containers(stack):
    second = stack.commit("v2", {"003_b": "SELECT 3;", "002_a": "SELECT 2;"})
    done = stack.deploy(second)
    assert done.returncode == 0, done.stdout + done.stderr
    assert stack.get("ledger") == ["001_base", "002_a", "003_b"]
    calls = stack.get("calls")
    build = next(i for i, call in enumerate(calls) if call.startswith("compose build"))
    applied = next(i for i, call in enumerate(calls) if "INSERT INTO schema_migrations" in call)
    up = next(i for i, call in enumerate(calls) if call.startswith("compose up"))
    assert build < applied < up
    assert stack.get("sql")[0].startswith("containers: img-v1 sql: SET lock_timeout = '5s'")
    assert (stack.running(), stack.tree()) == ({"img-v2"}, "v2")
    assert (stack.ref("deployed"), stack.ref("previous")) == (second, stack.first)
    assert stack.rollback_tags() == {stack.first}


@pytest.mark.parametrize(("sql", "said"), [
    ("DROP TABLE users;", "DROP TABLE users"),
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
    assert done.returncode == 22
    assert "учёт миграций не читается" in done.stdout
    _untouched(stack)


def test_failed_build_stops_before_the_swap(stack):
    stack.set("fail_build", "")
    done = stack.deploy(stack.commit("v2", {"002_a": "SELECT 2;"}))
    assert done.returncode == 22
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
    assert stack.rollback_tags() == {second}

    done = stack.rollback()
    assert done.returncode == 0, done.stdout + done.stderr
    assert (stack.running(), stack.tree(), stack.ref("deployed")) == ({"img-v2"}, "v2", second)
    assert not (stack.checkout / ".git/vera3-deploy-dirty").exists()

    assert stack.rollback().returncode == 19   # дальше сохранённых версий нет
    assert stack.running() == {"img-v2"}

    fourth = stack.commit("v4")   # входной скрипт принимает следующий коммит после отката
    assert stack.deploy(fourth).returncode == 0
    assert (stack.ref("deployed"), stack.ref("previous")) == (fourth, second)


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

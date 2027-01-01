"""Переключатели: разбор значений и совпадение реестра с кодом, docker-compose и docs/flags.md."""
from __future__ import annotations

import ast
import datetime
import re

import pytest
import yaml
from flag_reads import PACKAGES, ROOT, aliases, constants, modules, reachable, scan
from vera_shared import flags
from vera_shared.flags.office import INBOX, OFFICE
from vera_shared.flags.spec import PERMANENT, Flag
from vera_shared.flags.table import render

DOC = ROOT / "docs" / "flags.md"
SERVICES = yaml.safe_load((ROOT / "infra" / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
ENV = {name: {k: str(v) for k, v in (one.get("environment") or {}).items()} for name, one in SERVICES.items()}
#: Та же программа и то же окружение, что у dashboard: в реестре отдельно не называется.
WORKER, READER = ENV.pop("pult-worker"), ENV.pop("dashboard-reader")

#: Окружение без выбора поведения: секреты, адреса, данные настройки, размеры и сроки.
#: Новая переменная, которая включает, выключает или выбирает поведение, описывается в vera_shared/flags.
NOT_FLAGS = frozenset("""
AGENT_STEP_TIMEOUT_S ALLOW_PLAINTEXT_TOKENS ALLOW_SESSION_SECRET_FALLBACK AVATAR_BATCH AVATAR_FETCH_INTERVAL_S
AVATAR_FETCH_TIMEOUT_S AVATAR_IDLE_SLEEP_S AVATAR_PAUSED_SLEEP_S BACKFILL_DAYS_BACK BACKFILL_MAX_PER_DIALOG BEER_AI_CHANNEL_ID
BROKER_JOB_DEADLINE_S BROKER_MANAGEMENT_KEY BROKER_PROJECT_KEY BROKER_TIMEOUT_S BROKER_URL CF_ANALYTICS_ACCOUNT
CF_ANALYTICS_TOKEN CONSOLE_BASE_URL CONSOLE_LIBRARY_DIR CONSOLE_LOGIN_HOSTS DASHBOARD_BASE_URL DATABASE_URL
DB_APPLICATION_NAME DB_MAX_OVERFLOW DB_POOL_SIZE DISPATCHER_HEARTBEAT DISPATCHER_HOST DUET_APPROVAL_SECRET DUET_WAKE_ROUTINE
FINANCE_HEARTBEAT GATEWAY_MAX_BODY_BYTES GATEWAY_URL GITHUB_TOKEN GMAIL_CLIENT_ID GMAIL_CLIENT_SECRET
GMAIL_CURSOR_OVERLAP_H GMAIL_MAX_PER_RUN GMAIL_POLL_S HOSTNAME HUB_HEALTH_INTERVAL_S HUB_SEARCH_KEY HUB_SECRET_KEY
GSC_OAUTH_CLIENT_ID GSC_OAUTH_CLIENT_SECRET
NAS_QUEUE_PRODUCER_TOKEN NAS_QUEUE_WORKER_TOKEN NAS_QUEUE_OFFICIAL_BTIH
STEPAN_DEMO_INGRESS_KEY STEPAN_PUBLIC_BROKER_PROJECT_KEY
INTERNAL_SECRET KNOWLEDGE_FACTS_BATCH KNOWLEDGE_QUEUE_BATCH
KNOWLEDGE_QUEUE_INTERVAL_S KNOWLEDGE_QUEUE_START_DELAY_S LOG_LEVEL MCP_RO_DATABASE_URL MEDIA_BATCH MEDIA_LEASE_MIN
MEDIA_POLL_S MEDIA_VISION_DEADLINE_S OFFICE_BROKER_EXECUTORS OFFICE_BROKER_EXECUTOR_KEY OFFICE_BROKER_URL
OFFICE_CI_DEPLOY_RECEIPTS OFFICE_GITHUB_TOKEN_FILE OFFICE_PROBE_BINDING OFFICE_SERVICE_TOKENS OWNER_TELEGRAM_ID OWN_BOT_IDS OWN_BOT_USERNAMES
PULT_MCP_KEY PULT_WORKER_HEARTBEAT QUICK_ANSWER_DEADLINE_S ROOM_OAUTH_INTERNAL_URL ROOM_OAUTH_KEY ROOM_PUSH_TARGETS ROSTER_CHAT_DELAY_S
ROSTER_MEMBER_CAP SEARCH_DEADLINE_S SEARCH_URL SESSION_SECRET SLACK_BOOTSTRAP_DAYS SLACK_DENY_CHANNELS SLACK_MAX_PAGES SLACK_POLL_S
SLACK_THREADS_PER_RUN SLACK_THREAD_WATCH_DAYS SLACK_UNREADABLE_RETRY_H SLACK_USER_TOKEN SNIFFER_CONNECTOR_KEY
SNIFFER_OWNER_HUB_TOKEN TELEGRAM_API_HASH TELEGRAM_API_ID TELEGRAM_BOT_TOKEN TELEGRAM_BOT_USERNAME
TELEGRAM_DUET_CLIENT_ID TELEGRAM_DUET_DIRECT_PER_DAY TELEGRAM_DUET_DIRECT_PER_MINUTE TELEGRAM_PHONE
TELEGRAM_SESSION_DIR TELEGRAM_TOOLS_URL TELEGRAM_UPLOAD_STORAGE_MIB TG_SEND_ALLOWED_CHATS TG_SEND_SECRET TOKEN_SECRET
TOKEN_STORAGE_KEY TOKEN_STORAGE_KEY_READ TRIAGE_BATCH_SIZE TRIAGE_CONCURRENCY
TRIAGE_GROUP_BATCH_MAX_CHARS TRIAGE_GROUP_BATCH_SIZE TRIAGE_HEARTBEAT_FILE TRIAGE_HEARTBEAT_STALE_S
TRIAGE_LINKS_BATCH TRIAGE_LINKS_INTERVAL_S TRIAGE_LINKS_MAX_BATCHES TRIAGE_LINKS_START_DELAY_S TRIAGE_PACE_S
TRIAGE_PAIR_ROLES_BATCH TRIAGE_PAIR_ROLES_INTERVAL_S TRIAGE_PAIR_ROLES_START_DELAY_S TRIAGE_PAIR_STATS_INTERVAL_S
TRIAGE_PAIR_STATS_START_DELAY_S TRIAGE_POLL_INTERVAL_S TRIAGE_REEMBED_BATCH TRIAGE_REEMBED_INTERVAL_S
TRIAGE_REL_CONCURRENCY TRIAGE_REL_MIN_IMPORTANCE TRIAGE_REL_TIMEOUT_S TRIAGE_STUCK_AFTER_S VERANDA_PAYMENT_MAILBOX
VERA_FINANCE_SOURCES VERA_FX_CRYPTO VERA_LISTENER_TOKEN VERA_MEDIA_QUEUE_TARGET VERA_TZ_OFFSET_H WA_SEND_SOCKET WA_SOCKET ZALO_SEND_SOCKET ZALO_SOCKET
""".split())

_SCALE = {"OFFICE_BROKER_AUTOSCALE", "OFFICE_BROKER_SCALE_MAX", "OFFICE_BROKER_RUN_PEAK_MB", "OFFICE_BROKER_HOST_RESERVE_MB"}
_REACT = {"TELEGRAM_REACT_ENABLED", "TELEGRAM_REACT_NOTIFY_PER_HOUR", "TELEGRAM_REACT_DRAFT_PER_HOUR"}
_BOT = {*_SCALE, *_REACT, "OFFICE_OFFER_MISSED"}
_BOT_AND_MCP = {*_BOT, "OFFICE_BROKER_GITHUB_REPOS", "OFFICE_BROKER_PROJECT_ACCESS", "OFFICE_OWNER_DISPATCH_CHATS",
                "TELEGRAM_DUET_SETUP"}
_PULT = {*_BOT_AND_MCP, "FINANCE_INBOX", "FINANCE_READ", "PULT_MCP_CLIENTS", "ROOM_OAUTH_ENABLED"}
#: Модуль с чтением загружается, но служба эту функцию не зовёт. Вызов появился — имя переезжает в services.
IDLE = {
    "mcp": _BOT - _SCALE,
    "bot-telegram": {"PULT_MCP_CLIENTS", "TELEGRAM_DUET_SETUP"},
    "dashboard": {*_BOT_AND_MCP, "MEMORY_AGENT_QUEUE", "MEMORY_MODELS"},
    "dispatcher": _PULT - _SCALE - {"ROOM_OAUTH_ENABLED", "TELEGRAM_DUET_SETUP", "FINANCE_INBOX", "FINANCE_READ",
                                     "OFFICE_BROKER_GITHUB_REPOS"},
    # The finance process no longer starts the Financier, so the console is not loaded there.
    "finance": {"FINANCE_BYBIT_LEDGER", "FINANCE_BYBIT_FUNDING_PAY", "FINANCE_READ", "PULT_MCP_CLIENTS"},
}


@pytest.mark.parametrize("raw", ["1", "true", "YES", " on "])
def test_on_is_recognised_the_same_way_everywhere(raw) -> None:
    assert all(flags.on(f.name, {f.name: raw}) for f in flags.FLAGS if f.kind == "toggle")
    assert all(flags.mode(f.name, {f.name: raw}) == "on" for f in flags.FLAGS if "on" in f.choices)


@pytest.mark.parametrize("raw", ["0", "false", "No", " off "])
def test_off_is_recognised_the_same_way_everywhere(raw) -> None:
    assert not any(flags.on(f.name, {f.name: raw}) for f in flags.FLAGS if f.kind == "toggle")
    assert all(flags.mode(f.name, {f.name: raw}) == "off" for f in flags.FLAGS if "off" in f.choices)


def test_an_empty_value_is_the_default_except_for_lists() -> None:
    assert flags.on("OFFICE_AUTO_PICKUP", {"OFFICE_AUTO_PICKUP": ""}) and flags.on("OFFICE_AUTO_PICKUP", {})
    assert flags.number("FINANCIER_NIGHT_HOUR", {"FINANCIER_NIGHT_HOUR": " "}) == 3
    assert flags.text("OFFICE_SELF_PICKUP", {}) == "muai,academy"
    assert flags.text("OFFICE_SELF_PICKUP", {"OFFICE_SELF_PICKUP": ""}) == ""
    assert flags.optional_text("GMAIL_MARK_READ_EXACT", {}) is None
    assert flags.optional_text("GMAIL_MARK_READ_EXACT", {"GMAIL_MARK_READ_EXACT": ""}) == ""


@pytest.mark.parametrize(("read", "name", "value"), [
    (flags.on, "FINANCE_FEED", True), (flags.mode, "OFFICE_FORGET_SESSIONS", "off"),
    (flags.mode, "OFFICE_DISPATCH", "old"), (flags.number, "TELEGRAM_REACT_MAX_AGE_MINUTES", 60)])
def test_an_unknown_value_is_an_error_in_the_log_and_the_default(caplog, read, name, value) -> None:
    flags._reported.clear()
    assert read(name, {name: "maybe"}) == value and read(name, {name: "maybe"}) == value
    [record] = caplog.records
    assert record.levelname == "ERROR" and name in record.getMessage()


def test_an_unknown_inbox_store_stops_the_start() -> None:
    with pytest.raises(ValueError, match="INBOX_STORE"):
        flags.mode("INBOX_STORE", {"INBOX_STORE": "maybe"})


def test_the_dispatcher_name_keeps_its_spelling() -> None:
    assert flags.mode("DISPATCHER_NAME", {"DISPATCHER_NAME": "Server_Dispatcher"}) == "Server_Dispatcher"


def test_a_flag_without_a_description_or_of_another_type_cannot_be_read() -> None:
    with pytest.raises(KeyError):
        flags.on("OFFICE_NEW_THING")
    with pytest.raises(TypeError):
        flags.on("INBOX_STORE")


@pytest.mark.parametrize("flag", flags.FLAGS, ids=lambda f: f.name)
def test_the_description_is_complete(flag: Flag) -> None:
    assert flag.parse(flag.default) == flag.default or flag.kind == "toggle"
    assert flag.purpose and set(flag.services) <= set(PACKAGES) and (flag.services or flag.gaps)
    assert bool(flag.choices) == (flag.kind == "mode") and not set(flag.services) & set(flag.gaps)
    if flag.until != PERMANENT:
        datetime.date.fromisoformat(flag.until)


def test_names_are_unique() -> None:
    assert len(flags.REGISTRY) == len(flags.FLAGS)


def test_every_read_flag_is_in_the_registry_and_every_one_there_is_read() -> None:
    through, _, _ = scan()
    assert {name for reads in through.values() for _, name in reads} == set(flags.REGISTRY)
    kinds = {"on": "toggle", "optional_text": "text"}
    wrong = {(m, n) for m, reads in through.items() for how, n in reads if flags.REGISTRY[n].kind != kinds.get(how, how)}
    assert not wrong


def test_flags_are_read_only_through_the_package() -> None:
    _, direct, keyed = scan()
    assert not {m: found for m, names in keyed.items() if (found := names & set(flags.REGISTRY))}
    unknown = {m: found for m, names in direct.items() if (found := names - NOT_FLAGS)}
    assert not unknown, "опишите переключатель в vera_shared/flags или внесите имя в NOT_FLAGS"
    assert "FINANCE_BYBIT_LEDGER" in constants()["dashboard.console.finance.bybit_worker"].values()  # разбор констант работает


def test_the_environment_is_seen_under_other_names() -> None:
    found = aliases(ast.parse("from os import getenv as g\nenv = os.environ\nread = os.environ.get\nother = d.get"))
    assert found == {"g", "env", "read"}


def test_compose_gives_every_flag_to_its_services_and_to_nobody_else() -> None:
    for flag in flags.FLAGS:
        assert {name for name, env in ENV.items() if flag.name in env} == set(flag.services), flag.name


@pytest.mark.parametrize("service", [WORKER, READER], ids=["pult-worker", "dashboard-reader"])
def test_the_same_program_has_the_environment_of_the_console(service: dict[str, str]) -> None:
    assert service["NAS_QUEUE_PRODUCER_TOKEN"] == ""
    pool = {"DB_POOL_SIZE", "DB_MAX_OVERFLOW"}  # размер пула у экранов и у циклов свой
    expected = {**ENV["dashboard"], "NAS_QUEUE_PRODUCER_TOKEN": ""}
    assert {k: v for k, v in service.items() if k not in pool} == {k: v for k, v in expected.items() if k not in pool}


def _compose_default(name: str, value: str) -> str:
    found = re.fullmatch(r"\$\{" + name + r"(:?)-(.*)\}", value)
    return found[2] if found else value


@pytest.mark.parametrize("flag", flags.FLAGS, ids=lambda f: f.name)
def test_the_compose_default_is_the_registry_default(flag: Flag) -> None:
    # A null compose mapping forwards the variable only when present; otherwise the service's default applies.
    given = {flag.default if SERVICES[service]["environment"][flag.name] is None else
             _compose_default(flag.name, ENV[service][flag.name]) for service in flag.services}
    expected = flag.default if flag.deployed is None else flag.deployed
    assert {flag.parse(value) for value in given} <= {flag.parse(expected)}


def test_an_empty_list_reaches_the_services_when_the_default_is_not_empty() -> None:
    """`:-` replaced an empty value with the default: an owner's empty list would come back full."""
    kept = {"OFFICE_SELF_PICKUP", "STALL_EXCLUDE_PROJECTS", "OFFICE_EXCLUDE_PREFIXES", "OFFICE_EXCLUDE_PROJECTS",
            "OFFICE_ACTIVE_ONLY_PROJECTS", "OFFICE_OWNER_VOICE_PRINCIPALS", "HUB_OAUTH_ACTORS", "HUB_DELEGATE_CLIENTS"}
    for name in kept:
        for service in flags.REGISTRY[name].services:
            assert ENV[service][name].startswith("${" + name + "-"), (service, name)


def test_a_service_gets_what_its_own_code_reads() -> None:
    through, _, _ = scan()
    for service, packages in PACKAGES.items():
        read = {n for m, reads in through.items() if m.partition(".")[0] in packages for _, n in reads}
        missing = {n for n in read if service not in (*flags.REGISTRY[n].services, *flags.REGISTRY[n].gaps)}
        assert not missing, service


def test_shared_code_does_not_leave_an_office_service_with_a_silent_default() -> None:
    """Диспетчер читал PM_ENGINE и приём почты, которых compose ему не передавал, и считал их выключенными."""
    through, _, _ = scan()
    for service in OFFICE:
        read = {n for m, reads in through.items() if m in reachable(service) for _, n in reads}
        known = {f.name for f in flags.FLAGS if service in (*f.services, *f.gaps)}
        assert read - known == IDLE[service], service


def test_the_storage_keys_reach_every_service_that_opens_saved_tokens() -> None:
    """Служба без нового ключа не прочитала бы токены после его включения. mcp и хаб берут свои ключи."""
    sealed = {m for m, tree in modules().items() if any(
        isinstance(n, ast.Call) and not any(k.arg == "secret" for k in n.keywords)
        and (getattr(n.func, "id", "") in {"encrypt", "decrypt"} or isinstance(n.func, ast.Attribute)
             and n.func.attr in {"encrypt", "decrypt"} and getattr(n.func.value, "id", "") == "crypto")
        for n in ast.walk(tree))}
    owners = {name for name, packages in PACKAGES.items() if any(m.partition(".")[0] in packages for m in sealed)}
    given = {name for name, env in ENV.items() if "TOKEN_STORAGE_KEY" in env}
    assert given == owners | {"finance"} == {n for n, env in ENV.items() if "TOKEN_STORAGE_KEY_READ" in env}
    assert all("TOKEN_SECRET" in ENV[name] for name in given)


def test_shared_settings_hold_no_secrets_and_are_equal_everywhere() -> None:
    for services in (OFFICE, INBOX):
        shared = {f.name for f in flags.FLAGS if set(services) <= set(f.services)}
        assert shared and all(len({ENV[s][name] for s in services}) == 1 for name in shared)
    for service in ("dispatcher", "finance"):
        assert not {n for n in ENV[service] if n.startswith(("TELEGRAM_BOT", "OFFICE_SERVICE", "MCP_", "ROOM_TOKENS"))}


def test_the_table_in_the_docs_is_the_registry() -> None:
    doc = DOC.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert render() in doc, "обновите таблицу: PYTHONPATH=shared python -m vera_shared.flags.table"

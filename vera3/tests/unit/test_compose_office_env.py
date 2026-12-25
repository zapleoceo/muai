"""mcp в docker-compose получает office-переменные; пустой токен-реестр сохраняет поведение (401)."""
from __future__ import annotations

from pathlib import Path

import yaml
from vera_shared.flags.office import OFFICE

COMPOSE = Path(__file__).resolve().parents[2] / "infra" / "docker-compose.yml"


def test_mcp_environment_has_office_vars() -> None:
    env = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["mcp"]["environment"]
    assert env["OFFICE_SERVICE_TOKENS"] == "${OFFICE_SERVICE_TOKENS:-}"
    assert env["OFFICE_ROOM"] == "${OFFICE_ROOM:-main}"
    assert env["OFFICE_AUTO_PICKUP"] == "${OFFICE_AUTO_PICKUP:-1}"
    dashboard = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["dashboard"]
    assert dashboard["environment"]["OFFICE_AUTO_PICKUP"] == env["OFFICE_AUTO_PICKUP"]
    dispatcher = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["dispatcher"]
    assert dispatcher["environment"]["OFFICE_AUTO_PICKUP"] == env["OFFICE_AUTO_PICKUP"]
    assert env["OWNER_TELEGRAM_ID"] == "${OWNER_TELEGRAM_ID:-0}"
    assert env["OFFICE_OWNER_DISPATCH_CHATS"] == "${OFFICE_OWNER_DISPATCH_CHATS:--1002884053196}"
    bot_env = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["bot-telegram"]["environment"]
    assert bot_env["OFFICE_OWNER_DISPATCH_CHATS"] == env["OFFICE_OWNER_DISPATCH_CHATS"]


def test_dispatcher_name_keeps_its_default_everywhere() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    for name in ("mcp", "dashboard", "dispatcher"):
        assert services[name]["environment"]["DISPATCHER_NAME"] == "${DISPATCHER_NAME:-Acer_Dispatcher}"


def test_offer_settings_are_the_same_in_every_service_that_reads_them() -> None:
    """One service without them silently stops offering the cards that another one accepts."""
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    for name in ("mcp", "bot-telegram", "dashboard", "dispatcher"):
        for key in ("OFFICE_DISPATCH_CANARY", "OFFICE_EXECUTOR_TIERS"):
            assert services[name]["environment"].get(key) == f"${{{key}:-}}", (name, key)


def test_offering_missed_cards_is_off_by_default_and_only_on_the_dispatching_bot() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    found = {name: cfg["environment"]["OFFICE_OFFER_MISSED"] for name, cfg in services.items()
             if "OFFICE_OFFER_MISSED" in (cfg.get("environment") or {})}
    assert found == {"bot-telegram": "${OFFICE_OFFER_MISSED:-off}"}


def test_forgetting_sessions_is_off_by_default_and_only_on_the_dashboard() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    found = {name: cfg["environment"]["OFFICE_FORGET_SESSIONS"] for name, cfg in services.items()
             if "OFFICE_FORGET_SESSIONS" in (cfg.get("environment") or {})}
    assert found == {"dashboard": "${OFFICE_FORGET_SESSIONS:-off}"}


def test_broker_executor_settings_are_opt_in_and_only_on_bot():
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    for key in ("EXECUTORS", "PROJECT_ACCESS", "URL", "EXECUTOR_KEY", "RELEASE_OWNER"):
        name = f"OFFICE_BROKER_{key}"
        default = "none" if key == "PROJECT_ACCESS" else ""
        assert services["bot-telegram"]["environment"][name] == "${" + name + ":-" + default + "}"
        assert all(name not in (s.get("environment") or {}) for k, s in services.items() if k != "bot-telegram")


def test_broker_autoscale_is_off_by_default_and_only_on_bot() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    defaults = {"AUTOSCALE": "off", "SCALE_MAX": "4", "RUN_QUOTA": "", "RUN_PEAK_MB": "",
                "HOST_RESERVE_MB": ""}
    for key, default in defaults.items():
        name = f"OFFICE_BROKER_{key}"
        assert services["bot-telegram"]["environment"][name] == "${" + name + ":-" + default + "}"
        others = {k for k, s in services.items() if name in (s.get("environment") or {})} - {"bot-telegram"}
        assert others == (set(OFFICE) - {"bot-telegram"} if key == "RUN_QUOTA" else set())


def test_single_file_probe_is_only_exposed_to_dashboard_and_defaults_off() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    flag = "OFFICE_DASHBOARD_FIXED_FILE_PROBE"
    assert services["dashboard"]["environment"][flag] == "${OFFICE_DASHBOARD_FIXED_FILE_PROBE:-0}"
    assert "OFFICE_DASHBOARD_FILE_UPLOADS" not in services["dashboard"]["environment"]
    assert all(flag not in (cfg.get("environment") or {}) for name, cfg in services.items() if name != "dashboard")


def test_reviewer_switch_is_the_same_for_both_services_and_off_by_default() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    users = {name for name, cfg in services.items() if "OFFICE_QA_ENGINE" in (cfg.get("environment") or {})}
    assert users == {"mcp", "dashboard"}
    assert {services[name]["environment"]["OFFICE_QA_ENGINE"] for name in users} == {"${OFFICE_QA_ENGINE:-0}"}


def test_pm_switch_is_the_same_everywhere_and_off_by_default() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    users = {name for name, cfg in services.items() if "PM_ENGINE" in (cfg.get("environment") or {})}
    assert users == {"bot-telegram", "dashboard", "mcp"}
    assert {services[name]["environment"]["PM_ENGINE"] for name in users} == {"${PM_ENGINE:-off}"}


def test_self_pickup_reaches_every_office_process_and_can_be_emptied() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    for name in ("mcp", "bot-telegram", "dashboard", "dispatcher"):
        assert services[name]["environment"]["OFFICE_SELF_PICKUP"] == "${OFFICE_SELF_PICKUP-muai}"


def test_every_inbox_process_knows_our_bot_ids() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    for name in ("dashboard", "dispatcher"):
        assert services[name]["environment"]["OWN_BOT_IDS"] == "${OWN_BOT_IDS:-}"
    assert "TELEGRAM_BOT_TOKEN" not in services["dispatcher"]["environment"]


def test_every_service_that_checks_the_telegram_grant_knows_the_client() -> None:
    """The bot without them answered "access revoked" to the owner's Send while the grant was alive."""
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    for key in ("ROOM_OAUTH_ENABLED", "TELEGRAM_DUET_CLIENT_ID"):
        values = {name: services[name]["environment"].get(key) for name in ("mcp", "bot-telegram", "ingestor-telegram")}
        assert None not in values.values() and len(set(values.values())) == 1, (key, values)


def test_every_process_that_gives_cards_has_the_same_estimate_of_a_card() -> None:
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    users = [name for name, one in services.items() if "OFFICE_PM_BATCHES" in (one.get("environment") or {})]
    assert sorted(users) == sorted(OFFICE)
    for name in users:
        assert services[name]["environment"]["OFFICE_BROKER_RUN_QUOTA"] == "${OFFICE_BROKER_RUN_QUOTA:-}"

"""Единое видимое имя исполнителя: «кто, где: чем занят»."""
import pytest
from vera_shared.office.agent_names import agent_name, model_title, place_title


@pytest.mark.parametrize(("model", "title"), [
    ("GPT6", "GPT-6"), ("GPT-6", "GPT-6"), ("gpt-6.3-astra", "GPT-6.3 Astra"),
    ("codex-sub/gpt-6.1-sol", "GPT-6.1 Sol"), ("GPT-6.1 Sol", "GPT-6.1 Sol"),
    ("claude-opus-5-6", "Claude Opus 5.6"), ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-haiku-4-5-20251001", "Claude Haiku 4.5"), ("opus-5.5", "Claude Opus 5.5"),
    ("Claude Opus 5.6", "Claude Opus 5.6"), ("other-model", "other-model"), ("Model 2", "Model 2"),
])
def test_model_title(model, title):
    assert model_title(model) == title


@pytest.mark.parametrize(("source", "place"), [
    ("ASUS ZenBook DESKTOP-916PLED", "Asus"), ("ACERDZ", "Acer"), ("AcerDZ", "Acer"),
    ("cloud", "Облако"), ("облако (Claude Duet routine)", "Облако"), ("Cloud Linux", "Облако"),
    ("server", "Hetzner"), ("VPS 7", "VPS 7"), ("unknown", ""), (None, ""),
])
def test_place_title(source, place):
    assert place_title(source) == place


def test_a_recognized_place_wins_over_an_unfamiliar_text():
    assert place_title("DESKTOP-1", "asus") == "Asus"


@pytest.mark.parametrize(("principal", "session", "label", "place", "name"), [
    ("claude-duet", "claude-code-office-review-2026-12-22", "Claude Code: ревью Офиса", "ASUS ZenBook DESKTOP-916PLED",
     "Claude, Asus: Ревью Офиса"),
    ("claude", "claude-acer-d-411f4c74", None, None, "Claude, Acer"),
    ("dot", "PM_Astra_Acer_finance", None, None, "Codex, Acer: Финансы"),
    ("dot", "6b13f907-8f0c-4a57-9b43-0a4f3f1f7a11", None, None, "Codex"),
    ("codex", "gpt-6.1-sol-server", "GPT-6.1 Sol · Hetzner", "server", "Codex, сервер"),
    ("claude", "claude-acer-2-20261222", "Claude, облачный контейнер (не Acer)", None, "Claude, облако"),
    ("claude", "s1", "Финансы", "AcerDZ", "Claude, Acer: Финансы"),
    ("claude", "s1", "Laptop 7 review_2026-12-22", "DESKTOP-916PLED", "Claude"),
    ("broker-claude", None, None, None, "Claude, сервер"),
    ("claude-cloud", None, None, None, "Claude, облако"),
    ("claude-cloud", "claude-cloud-20261230-1842-7f3a9c", None, "vm-7", "Claude, облако"),
    ("claude-cloud", "claude-cloud-20261230-1842-7f3a9c", "Офис", "cloud", "Claude, облако: Офис"),
    ("codex-cloud", "codex-cloud-20270102-0331-7f3a9c", None, "vm-7", "Codex, облако"),
    ("dot", None, None, None, "Дот"),
    ("dot", "DOT", None, None, "Дот"),
    ("claude-duet", None, None, None, "Дуэт"),
    ("owner", None, None, None, "Дима"),
    ("", "vera", None, None, "Вера"),
    ("", "", None, None, "Исполнитель"),
    ("", "Терра", None, None, "Терра"),
    ("", "unit_7", None, None, "Исполнитель"),
])
def test_agent_name(principal, session, label, place, name):
    assert agent_name(principal, session, label, place) == name


@pytest.mark.parametrize("session", ["claude_x_2026-12-22", "a1b2c3d4", "asus-office-status-1797864387691", "x@y_z-77"])
def test_codes_dates_and_ids_never_become_a_name(session):
    name = agent_name("claude", session)
    assert name.startswith("Claude")
    assert not any(char.isdigit() or char in "_@" for char in name)

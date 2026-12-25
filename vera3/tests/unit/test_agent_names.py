"""Единое видимое имя агента: «модель · место · подпись»."""
import pytest
from vera_shared.office.agent_names import (
    agent_name,
    agent_parts,
    model_title,
    place_title,
)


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


@pytest.mark.parametrize(("label", "model", "place", "name"), [
    ("ревью Офиса", "claude-opus-5-6", "Asus", "Claude Opus 5.6 · Asus · ревью Офиса"),
    ("Claude Acer · помощник A3", "claude-opus-5-6", "AcerDZ", "Claude Opus 5.6 · Acer · помощник A3"),
    ("Claude Acer · помощник A3", None, "Acer", "Acer · помощник A3"),
    ("Claude Duet", "claude-opus-5-6", "cloud", "Claude Opus 5.6 · Облако · Claude Duet"),
    ("DOT", "GPT6", "Acer", "GPT-6 · Acer · DOT"),
    ("Codex", "GPT-6", None, "GPT-6 · Codex"),
    ("Asus astra", "gpt-6.3-astra", "Asus", "GPT-6.3 Astra · Asus"),
    ("Asus Office Status", "GPT-6", "Asus", "GPT-6 · Asus · Office Status"),
    ("Acer Broker", None, "acer", "Acer · Acer Broker"),
    ("GPT-6.1 Sol · Hetzner", "gpt-6.1-sol", "server", "GPT-6.1 Sol · Hetzner"),
    ("6 задач", "GPT-6", None, "GPT-6 · 6 задач"),
    ("Acer Broker", None, None, "Acer Broker"),
    (None, None, None, ""),
])
def test_agent_name(label, model, place, name):
    assert agent_name(label, model, place) == name


def test_parts_keep_the_unknown_empty():
    assert agent_parts("Claude Acer Project Cleanup", "claude-opus-5-6", "Acer") == ("Claude Opus 5.6", "Acer", "Project Cleanup")
    assert agent_parts("Site Launch", None, None) == ("", "", "Site Launch")

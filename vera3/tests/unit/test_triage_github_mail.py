"""Проект уведомлений GitHub: карта репозиториев важнее догадки модели."""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..",
    "services", "brain-triage", "src",
))

from brain_triage.postprocess import postprocess_triage
from vera_shared.projects.rules import GITHUB_REPO_TO_PROJECT, VALID_PROJECTS

SENDER = "Some Author <notifications@github.com>"
CI_SUBJECT = "[zapleoceo/muai] Run failed: tests - master (0000000)"


def _project(guess: str, sender: str = SENDER, subject: str | None = CI_SUBJECT,
             source: str = "gmail") -> str:
    meta = {"from": sender} if subject is None else {"from": sender, "subject": subject}
    return postprocess_triage({"project": guess}, source, meta)["project"]


def test_map_uses_only_the_vocabulary():
    assert set(GITHUB_REPO_TO_PROJECT.values()) <= VALID_PROJECTS


@pytest.mark.parametrize(("subject", "expected"), [
    (CI_SUBJECT, "other"),
    ("Re: [ZapleoCeo/MuAI] Fix the thing (PR #1)", "other"),
    ("[zapleoceo/sim] Run failed: ci - main (0000000)", "other"),
    ("[zapleoceo/sniffer] Run failed: ci - main (0000000)", "other"),
    ("[zapleoceo/stepan2] Run failed: ci - main (0000000)", "itstep"),
    ("[zapleoceo/veranda_my] Run failed: ci - main (0000000)", "veranda"),
])
def test_mapped_repository_beats_the_model(subject, expected):
    assert _project("veranda", subject=subject) == expected


@pytest.mark.parametrize("subject", [
    "[example/unknown] Run failed: ci - main (0000000)",
    "(no subject)",
    "Run failed in zapleoceo/muai",
    None,
])
def test_unknown_repository_is_never_veranda(subject):
    assert _project("veranda", subject=subject) == "other"


def test_unknown_repository_keeps_other_guesses():
    assert _project("itstep", subject="[example/unknown] Issue (#1)") == "itstep"


@pytest.mark.parametrize("sender", [
    "GitHub <notifications@github.com.example.org>",
    "notifications@github.com <someone@example.org>",
    "notifications@example.org",
    "Veranda Supplier <orders@example.com>",
])
def test_other_senders_are_left_to_the_model(sender):
    assert _project("veranda", sender=sender) == "veranda"


def test_other_sources_and_missing_metadata_are_untouched():
    assert _project("veranda", source="telegram") == "veranda"
    assert postprocess_triage({"project": "veranda"}, "gmail")["project"] == "veranda"

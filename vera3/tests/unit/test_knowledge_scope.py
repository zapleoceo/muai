"""vera_shared.knowledge.scope — доступ закрыт по умолчанию и наследуется от источников."""
from __future__ import annotations

from vera_shared.knowledge.scope import (
    Origin,
    Reader,
    SourceScope,
    all_allowed,
    filter_visible,
    origin_allowed,
    reader_of,
)

REGISTRY = {
    ("telegram", "dima"): SourceScope("telegram", "dima", enabled=True),
    ("jira", "itstep"): SourceScope("jira", "itstep", enabled=True, contour="jira"),
    ("gmail", "old"): SourceScope("gmail", "old", enabled=True, revoked=True),
    ("slack", "off"): SourceScope("slack", "off", enabled=False, contour="itstep"),
}
PERSONAL = Origin("telegram", "dima", personal=True)
WORK = Origin("jira", "itstep", personal=False)
SYNTH = Origin("fixture", None, personal=False, synthetic=True)


def test_reader_roles_come_from_session():
    assert reader_of("claude-duet", None) is Reader.PERSONAL_AGENT
    assert reader_of("dot", "DOT") is Reader.PERSONAL_AGENT
    assert reader_of("dot", "dev") is Reader.UNKNOWN
    assert reader_of("x", None, owner=True) is Reader.OWNER
    assert reader_of("x", None, work=True) is Reader.WORK
    assert reader_of("x", None, developer=True) is Reader.DEVELOPER


def test_personal_context_only_for_owner_and_personal_agents():
    assert origin_allowed(PERSONAL, Reader.OWNER, REGISTRY)
    assert origin_allowed(PERSONAL, Reader.PERSONAL_AGENT, REGISTRY)
    assert not origin_allowed(PERSONAL, Reader.WORK, REGISTRY)
    assert not origin_allowed(PERSONAL, Reader.DEVELOPER, REGISTRY)
    assert not origin_allowed(PERSONAL, Reader.UNKNOWN, REGISTRY)


def test_work_reader_only_allowed_contour_and_explicit_work_mark():
    assert origin_allowed(WORK, Reader.WORK, REGISTRY)
    assert not origin_allowed(Origin("jira", "itstep", personal=None), Reader.WORK, REGISTRY)
    assert not origin_allowed(Origin("telegram", "dima", personal=False), Reader.WORK, REGISTRY)


def test_disabled_revoked_and_unknown_sources_closed_for_everyone():
    for origin in (Origin("gmail", "old", None), Origin("slack", "off", False), Origin("new", "x", False)):
        for reader in Reader:
            assert not origin_allowed(origin, reader, REGISTRY)


def test_developers_get_synthetic_only_and_synthetic_never_leaks_as_real():
    assert origin_allowed(SYNTH, Reader.DEVELOPER, REGISTRY)
    assert not origin_allowed(WORK, Reader.DEVELOPER, REGISTRY)
    assert not origin_allowed(SYNTH, Reader.OWNER, REGISTRY)


def test_multi_source_needs_every_origin_and_empty_is_denied():
    assert not all_allowed([WORK, PERSONAL], Reader.WORK, REGISTRY)
    assert all_allowed([WORK, PERSONAL], Reader.OWNER, REGISTRY)
    assert not all_allowed([], Reader.OWNER, REGISTRY)


def test_filter_before_build_and_output():
    pages = {"jira-page": [WORK], "family-page": [PERSONAL], "mixed": [WORK, PERSONAL], "orphan": []}
    shown = filter_visible(pages, lambda name: pages[name], Reader.WORK, REGISTRY)
    assert shown == ["jira-page"]

from dataclasses import replace

import pytest
from vera_shared.room.qa_membership import Inventory, Source, inclusion, membership

A = Source("a", 1, "a" * 40)
B = Source("b", 2, "b" * 40)
OLD = Inventory("muai", 3, "c" * 40, "d" * 40, (A, B))
NEW = Inventory("muai", 3, "e" * 40, "f" * 40, (A,))


def check(source=B, package=NEW, verified=NEW, live=True, wait=False):
    return membership(source=source, repo=package.repo, pr=package.pr, head=package.head,
                      tree=package.tree, verified=verified, current_lease=live, paused_or_waiting=wait)


def test_removed_source_cannot_follow_a_previous_review():
    assert check(package=OLD, verified=OLD) == "review"
    assert check(verified=OLD) == "defer"
    assert check(A) == "review"
    assert check() == "stale"
    assert check(replace(A, sha=B.sha)) == "stale"


@pytest.mark.parametrize("inventory", [None, replace(NEW, tree=OLD.tree), replace(NEW, repo="other"),
                                       replace(NEW, sources=(B, B)), replace(NEW, pr=4)])
def test_ambiguous_or_unavailable_evidence(inventory):
    assert check(verified=inventory) == "defer"


def test_pause_and_lease_take_precedence():
    assert check(live=False) == check(wait=True) == "hold"


def test_single_source():
    assert check(Source("one", NEW.pr, NEW.head), verified=None) == "review"


def test_reverted_ancestor_and_mixed_edits():
    base = {"old": "file abc", "mode": "100644 def"}
    source = {"new": "file abc", "mode": "100755 def"}
    assert inclusion(base, source, base, complete=True) == "removed"
    assert inclusion(base, source, {**source, "other": "x"}, complete=True) == "included"
    assert inclusion(base, source, {**base, **source}, complete=True) == "unknown"
    assert inclusion(base, source, source, complete=False) == "unknown"
    assert inclusion(base, base, source, complete=True) == "unknown"


def test_deleted_file_needs_complete_tree():
    base = {"expired": "file abc"}
    assert inclusion(base, {}, {}, complete=False) == "unknown"
    assert inclusion(base, {}, {}, complete=True) == "included"


def test_replacement_release_requires_explicit_resubmission_and_new_inventory():
    replacement = Inventory("muai", 4, "1" * 40, "2" * 40, (A, Source("c", 5, "3" * 40)))
    # A receipt from the retired package cannot authorize even the surviving source.
    assert check(A, replacement, OLD) == "defer"
    assert check(A, OLD, replacement) == "defer"
    assert check(A, replacement, replacement) == "review"
    assert check(B, replacement, replacement) == "stale"
    assert check(B, replacement, replacement, wait=True) == "hold"
    assert check(B, replacement, replacement, live=False) == "hold"

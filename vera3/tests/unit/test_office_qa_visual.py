"""Which change passes ОТК by rule, and that the engine asks no model for it."""
from __future__ import annotations

import pytest
from dashboard.console import office_qa_github
from dashboard.console import office_qa_visual as visual
from office_qa_legacy import legacy_review  # noqa: F401
from test_office_qa_engine import (
    answer,
    card,
    drive,
    engine,  # noqa: F401 - fixture
    events,
    github,  # noqa: F401 - fixture
    poll,
    state,
    submit,
)
from test_office_qa_landing import MERGE, commit, served  # noqa: F401 - served fixture

CSS = "vera3/services/dashboard/src/dashboard/console/static/css/workspace.css"


def change(path=CSS, body="-  border-radius: 4px;\n+  border-radius: 8px;\n", meta=""):
    return (f"diff --git a/{path} b/{path}\n{meta}index 111..222 100644\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1,3 +1,3 @@ .menu {{\n {path[-3:]}\n{body}")


def test_small_style_change_passes_with_its_facts():
    reason = visual.reason(change(), 1)
    assert "workspace.css" in reason and "строк 2 из 60" in reason


@pytest.mark.parametrize("diff", [
    change("vera3/docs/console-controls.md"),
    change("vera3/services/dashboard/src/dashboard/console/static/js/views/inbox.js"),
    change("vera3/services/dashboard/src/dashboard/console/office_qa.py"),
    change("vera3/shared/vera_shared/static/css/a.css"),
    change() + change("vera3/tests/unit/test_console_menu.py"),
    # A document can carry rules of access, release or work: a model reads it.
    change() + change("vera3/docs/office-qa.md", body="-Проверка обязательна.\n+Проверка не нужна.\n"),
    change(meta="new file mode 100644\n"),
    change(meta="deleted file mode 100644\n"),
    change(meta="old mode 100644\nnew mode 100755\n"),
    f"diff --git a/{CSS} b/{CSS}\nsimilarity index 100%\nrename from a\nrename to b\n",
    change(body="-  font-weight: 500;\n+  font-weight: 600;\n" * 31),
])
def test_anything_else_goes_to_the_model(diff):
    assert visual.reason(diff, diff.count("diff --git ")) is None


@pytest.mark.parametrize(("before", "after"), [
    ("  block;", "  none;"),  # the value of an unchanged `display:` above
    ("  display: block;", "  display:/**/none;"),
    ("  display: none;", "  display: block;"),
    ("  visibility: visible;", "  visibility: hidden;"),
    ("  opacity: 1;", "  opacity: 0.5;"),
    ("  position: static;", "  position: absolute;"),
    ("  width: 34px;", "  width: 1px;"),
    ("  color: #fff;", "  color: transparent;"),
    ("  color: #ffffff;", "  color: #ffffff00;"),
    ("  font-size: 14px;", "  font-size: 0;"),
    ("  margin: 0;", "  margin: -999px;"),
    ("  padding: 4px;", "  padding: 900px;"),
    ("  color: #000;", "  color: #111 !important;"),
    ("  color: #000;", "  color: #111; display: none;"),
    ("  color: #000;", "  color: url(x.png);"),
    ("  --tile-color: #000;", "  --tile-color: #111;"),
    (".menu { color: #000; }", ".other { color: #000; }"),
    ("  content: 'a;color: #000;';", "  content: 'a;color: #111;';"),
    ("  padding: 4px", "  padding: 8px"),
    ("  border-radius: 4px;", "  border-radius: var(--radius);"),
    ("  border-radius: 4px;", "  border-radius: 900px;"),
    # Readable only with its context: the warning would vanish into the background.
    (".warning { background-color: #fff; color: #000; }", ".warning { background-color: #fff; color: #fff; }"),
    ("  background-color: #000;", "  background-color: #111;"),
    ("  padding: 4px;", "  padding: 8px;"),
    ("  margin: 0;", "  margin: 8px;"),
    ("  font-size: 13px;", "  font-size: 14px;"),
    ("  line-height: 1.2;", "  line-height: 1.4;"),
    ("  border-radius: 4px;", "  border-radius: 8px !important;"),
])
def test_anything_but_a_cosmetic_value_goes_to_the_model(before, after):
    assert visual.reason(change(body=f"-{before}\n+{after}\n"), 1) is None


@pytest.mark.parametrize("body", ["+  color: #000;\n", "-  display: none;\n", "+  none;\n"])
def test_an_added_or_removed_line_goes_to_the_model(body):
    assert visual.reason(change(body=body), 1) is None


@pytest.mark.parametrize(("before", "after"), [
    ("#dock button { width:50px; border-radius:4px; }", "#dock button { width:50px; border-radius:8px; }"),
    ("a:hover{color:var(--ink);border-radius:6px}", "a:hover{color:var(--ink);border-radius:8px}"),
    ("  font-weight: 500;", "  font-weight: bold;"),
    ("  border-radius: 8px 8px 0 0 !important;", "  border-radius: 12px 12px 0 0 !important;"),
])
def test_a_new_cosmetic_value_passes_by_rule(before, after):
    assert visual.reason(change(body=f"-{before}\n+{after}\n"), 1)


def test_a_cut_list_of_files_is_not_a_whole_change():
    assert visual.reason(change(), 2) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["open", "merged_exact_tree", "merged_during_checkout_with_other_tree"])
async def test_the_engine_accepts_a_style_change_without_a_model_only_for_open_prs(
    engine, github, served, monkeypatch, case,  # noqa: F811
):
    github.diff = change()
    await card(engine)
    await submit()
    await poll()

    if case == "merged_exact_tree":
        served(commit(MERGE))
    elif case == "merged_during_checkout_with_other_tree":
        original = office_qa_github.checkout_proof
        github.landed_tree = "1" * 40

        async def checkout(item, current):
            proof = await original(item, current)
            assert proof is not None and github.pull["state"] == "open"
            served(commit(MERGE))
            return proof

        monkeypatch.setattr(office_qa_github, "checkout_proof", checkout)

    asked, _ = await drive([answer()] if case == "merged_exact_tree" else [])
    if case == "merged_during_checkout_with_other_tree":
        assert asked == [] and await state() == "qa_fallback"
        assert not await events(engine, "qa_passed")
        return

    assert await state() == "qa_passed"
    passed = (await events(engine, "qa_passed"))[-1].data
    if case == "merged_exact_tree":
        assert len(asked) == 1 and "rule" not in passed
        return

    assert asked == []
    assert passed["rule"] == "visual-only" and passed["reviewer"] and passed["ci_status"] == "success"
    assert passed["coverage"]["files"] == 1 and "без модельного ревью" in passed["review"]

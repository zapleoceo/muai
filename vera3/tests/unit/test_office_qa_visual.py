"""Which change passes ОТК by rule, and that the engine asks no model for it."""
from __future__ import annotations

import pytest
from dashboard.console import office_qa_visual as visual
from test_office_qa_engine import (
    card,
    drive,
    engine,  # noqa: F401 - fixture
    events,
    github,  # noqa: F401 - fixture
    poll,
    state,
    submit,
)

CSS = "vera3/services/dashboard/src/dashboard/console/static/css/workspace.css"


def change(path=CSS, body="-  padding: 4px;\n+  padding: 8px;\n", meta=""):
    return (f"diff --git a/{path} b/{path}\n{meta}index 111..222 100644\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -1,3 +1,3 @@ .menu {{\n {path[-3:]}\n{body}")


def test_small_style_change_passes_with_its_facts():
    reason = visual.reason(change(), 1)
    assert "workspace.css" in reason and "строк 2 из 60" in reason


def test_docs_may_go_with_the_style_change():
    assert visual.reason(change() + change("vera3/docs/console-controls.md"), 2)


@pytest.mark.parametrize("diff", [
    change("vera3/docs/console-controls.md"),
    change("vera3/services/dashboard/src/dashboard/console/static/js/views/inbox.js"),
    change("vera3/services/dashboard/src/dashboard/console/office_qa.py"),
    change("vera3/shared/vera_shared/static/css/a.css"),
    change() + change("vera3/tests/unit/test_console_menu.py"),
    change(meta="new file mode 100644\n"),
    change(meta="deleted file mode 100644\n"),
    change(meta="old mode 100644\nnew mode 100755\n"),
    f"diff --git a/{CSS} b/{CSS}\nsimilarity index 100%\nrename from a\nrename to b\n",
    change(body="+  color: red;\n" * 61),
    change(body="+  background: url(x.png);\n"),
    change(body="+  background:\n+    URL (//host.example/x);\n"),
    change(body="+@import 'other.css';\n"),
    change(body="+  display: none;\n"),
    change(body="+  display:\n+  none;\n"),
    change(body="+  visibility: hidden;\n"),
    change(body="+  opacity: 0;\n"),
    change(body="+  pointer-events: none;\n"),
    change(body="+  content: 'ok';\n"),
    change(body="+  background: u\\72l(x);\n"),
])
def test_anything_else_goes_to_the_model(diff):
    assert visual.reason(diff, diff.count("diff --git ")) is None


@pytest.mark.parametrize("body", ["+  opacity: 0.5;\n", "+  visibility: visible;\n", "-  display: none;\n"])
def test_ordinary_look_is_not_mistaken_for_hiding(body):
    assert visual.reason(change(body=body), 1)


def test_a_cut_list_of_files_is_not_a_whole_change():
    assert visual.reason(change(), 2) is None


@pytest.mark.asyncio
async def test_the_engine_accepts_a_style_change_without_a_model(engine, github):  # noqa: F811
    github.diff = change()
    await card(engine)
    await submit()
    await poll()

    asked, _ = await drive([])

    assert asked == [] and await state() == "qa_passed"
    passed = (await events(engine, "qa_passed"))[-1].data
    assert passed["rule"] == "visual-only" and passed["reviewer"] and passed["ci_status"] == "success"
    assert passed["coverage"]["files"] == 1 and "без модельного ревью" in passed["review"]

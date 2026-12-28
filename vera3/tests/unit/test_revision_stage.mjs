import assert from "node:assert/strict";
import test from "node:test";
import { stage } from "../../services/dashboard/src/dashboard/console/static/js/views/revision.js";
import { when } from "../../services/dashboard/src/dashboard/console/static/js/format.js";

const checked = "2026-12-28T08:57:00Z";
const row = {sync: "stale", checked, state: "open", ci: "running"};
const warning = "Данные устарели · нужна сверка";

test("stale snapshots keep the last confirmed stage and local time", () => {
  assert.equal(stage(row), warning + " · На " + when(checked) + " — CI · идёт");
  assert.equal(stage({...row, state: "merged", release: "deployed"}),
    warning + " · На " + when(checked) + " — Выпущено");
  assert.equal(stage({...row, sync: "fresh"}), "CI · идёт");
  assert.equal(stage({...row, sync: "fresh", changed: true}), "Новый коммит · сверить версию");
});

test("incomplete snapshots do not invent a stage or a timestamp", () => {
  assert.equal(stage({sync: "stale"}), warning);
  assert.equal(stage({...row, checked: "invalid"}), warning);
  assert.equal(stage({...row, ci: null}), warning);
  assert.equal(stage({...row, state: "merged"}), warning);
});

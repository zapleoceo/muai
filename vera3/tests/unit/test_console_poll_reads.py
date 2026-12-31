"""Exercise the real store scheduling in Node, without a browser or network."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

STORE = Path(__file__).resolve().parents[2] / (
    "services/dashboard/src/dashboard/console/static/js/store.js"
)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required")
@pytest.mark.parametrize("scenario", ["resource", "snapshot"])
def test_background_reads_never_overlap(scenario: str) -> None:
    source = STORE.read_text().replace(
        'import { api } from "./api.js";', "const api = {};",
    ).replace(
        'import { boardColumn, GROUPS, statusOf } from "./ui.js";',
        "const boardColumn = x => x, GROUPS = [], statusOf = x => x;",
    )
    check = r'''
const assert = (await import('node:assert/strict')).default;
const tick = () => new Promise(resolve => setImmediate(resolve));
let total0 = 0; let total = 0, running = 0, peak = 0;
const releases = [];
function load() {
  total++; running++; peak = Math.max(peak, running);
  return new Promise(resolve => releases.push(() => {
    running--; resolve({items: [], cursor: total});
  }));
}
if (SCENARIO === 'resource') {
  store.define('probe', {topics: ['probe'], keyOf: x => x.id, load});
  store.subscribe('probe', () => {});
  const first = store.current('probe');
  const pending = [store.reread('probe'), store.reread('probe'), store.topic('probe', 1)];
  assert.equal(total, 1);
  releases.shift()(); await first; await tick();
  assert.equal(total, 2);
  releases.shift()(); await Promise.all(pending); await tick();
  const delta = store.topic('probe', 2);
  const timer = store.reread('probe');
  assert.equal(total, 3);
  releases.shift()(); await delta; await tick();
  assert.equal(total, 4);
  releases.shift()(); await timer;
} else {
  const first = activityFeed(load);
  store.topic('tasks', String(++total0));
  const second = activityFeed(load);
  store.topic('tasks', String(++total0));
  const third = activityFeed(load);
  assert.equal(total, 1);
  releases.shift()(); await first; await tick();
  assert.equal(total, 2);
  releases.shift()();
  assert.deepEqual(await second, await third);
}
assert.equal(peak, 1);
assert.equal(running, 0);
'''.replace("SCENARIO", repr(scenario))
    subprocess.run(
        ["node", "--input-type=module"], input=source + check,
        text=True, capture_output=True, check=True, timeout=15,
    )

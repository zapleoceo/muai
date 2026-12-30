"""Exercise the browser's real permission model without a browser runtime."""
from __future__ import annotations

import shutil
import subprocess
from base64 import b64encode
from pathlib import Path

import pytest


def test_nested_call_keeps_rights_without_an_unsupported_switch() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    module = (Path(__file__).resolve().parents[2] / "services/dashboard/src/dashboard/console"
              / "static/js/views/agent-access-model.js")
    script = """
import assert from 'node:assert/strict';
const {accessModel, accessOf, GROUPS} = await import(process.argv[1]);
const connector = {id:'vera/notes', enabled:true, state:'ok'};
const base = {rev:1, allow:['vera/notes'], direct:[], inherited:['vera/notes']};
const model = accessModel(null, {connectors:[connector], subjects:[
  {...base, id:'role:vera:secretary', label:'Secretary', parent:null, connector_reader:true},
  {...base, id:'tool:vera:dispatcher', label:'Dispatcher', parent:'role:vera:secretary', connector_reader:false},
  {...base, id:'tool:vera:draft', label:'Draft', parent:'role:vera:secretary', connector_reader:true},
  {...base, id:'persona:report', label:'Report', parent:null, connector_reader:true},
]});
assert.deepEqual(GROUPS.map(g=>g[0]), ['client','agent']);
assert.equal(model.subjects.filter(s=>!s.parent).length, 2);
const dispatcher = model.subjects.find(s=>s.id==='tool:vera:dispatcher');
assert.equal(dispatcher.parent, 'role:vera:secretary');
assert.equal(accessOf(model, dispatcher, connector).level, 'read');
assert.equal(accessOf(model, dispatcher, connector).change, false);
const draft = model.subjects.find(s=>s.id==='tool:vera:draft');
assert.equal(accessOf(model, draft, connector).change, true);
assert.equal(accessOf(model, draft, connector).how, 'По должности');
assert.equal(model.subjects.find(s=>s.id==='role:vera:secretary').role, true);
"""
    module_url = "data:text/javascript;base64," + b64encode(module.read_bytes()).decode("ascii")
    result = subprocess.run([node, "--input-type=module", "-e", script, module_url],
                            check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr

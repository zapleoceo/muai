"""The actual chart component saves identity-based preferences before reloading."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_centered_checkboxes_save_all_off_on_and_new_mount() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for chart component checks")
    component = (
        Path(
            "services/dashboard/src/dashboard/console/static/js/views/finance-centered.js"
        )
        .resolve()
        .as_uri()
    )
    script = r"""
import assert from 'node:assert/strict';
class Element {
  constructor(tag) { this.tag=tag; this.children=[]; this.attrs={}; this.style={setProperty(){}}; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children=children; }
  setAttribute(key,v) { this.attrs[key]=String(v); }
  querySelectorAll() { return nodes(this).slice(1); }
}
const nodes=n=>n instanceof Element?[n,...n.children.flatMap(nodes)]:[];
globalThis.document = {createElement:tag=>new Element(tag),createElementNS:(_,tag)=>new Element(tag)};
globalThis.FormData = class {
  constructor(form) { this.form=form; }
  getAll(name) { return nodes(this.form).filter(n=>n.name===name && n.checked).map(n=>n.value); }
  get(name) { return nodes(this.form).find(n=>n.name===name).children.find(n=>n.selected).value; }
};
const {financeCentered} = await import(process.argv[1]);
let excluded=['c'], rev=0;
const writes=[];
const finance=async (url,body)=>{
  if (body) {
    assert.equal(url,'/balances/selection');
    assert.equal(body.currency,'UAH');
    assert.equal(body.rev,rev);
    assert.match(body.month,/^\d{4}-\d{2}$/);
    writes.push(body);
    excluded=body.excluded;
    rev++;
    return {};
  }
  return {today:'2026-12-31',radius:1,dates:['2026-12-30','2026-12-31','2027-01-01'],
    actual:['100','100'],actual_coverage:[1,1],forecast:[{low:'98',center:'98',high:'98',items:[],item_count:0}],
    accounts:['a','b'].map(id=>({id,name:'Карта',source:'Журнал',currency:'UAH',excluded:excluded.includes(id)})),
    selection_revisions:{UAH:rev},selection_excluded:{UAH:excluded},
    coverage:{selected:2,anchored:2,planned:1,estimated:0,unmodelled:0,unassigned:0,missing_rates:[]}};
};
const ready=()=>new Promise(resolve=>setImmediate(resolve));
let root=financeCentered(finance);
await ready();
const boxes=()=>nodes(root).filter(n=>n.name==='account');
const form=()=>nodes(root).find(n=>n.tag==='form');
assert.deepEqual(boxes().map(n=>n.checked),[true,true]);
boxes()[1].checked=false;
await form().onsubmit({preventDefault(){}});
assert.deepEqual(writes.at(-1).excluded,['b','c']);
root=financeCentered(finance);
await ready();
assert.deepEqual(boxes().map(n=>n.checked),[true,false]);
boxes().forEach(n=>{n.checked=false;});
await form().onsubmit({preventDefault(){}});
assert.deepEqual(writes.at(-1).excluded,['a','b','c']);
assert.ok(nodes(root).some(n=>n.tag==='summary' && n.children.includes('Счета · не выбраны')));
boxes().forEach(n=>{n.checked=true;});
await form().onsubmit({preventDefault(){}});
assert.deepEqual(writes.at(-1).excluded,['c']);
await form().onsubmit({preventDefault(){}});
assert.equal(writes.length,3);
"""
    subprocess.run(
        [node, "--input-type=module", "-e", script, component],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )

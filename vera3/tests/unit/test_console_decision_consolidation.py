"""Exercise the real route table and Studio policy editor without a browser runtime."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parents[2] / "services/dashboard/src/dashboard/console/static/js"


def test_routes_menu_and_six_profile_policy_edits() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    script = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
const modules = new Map();
let content, response, writes=[], reloads=0;
const h=(tag,attrs,...children)=>({tag,...attrs,children});
const kit={h,box:(cls,...children)=>h('div',{class:cls},...children),
  button:(text,click)=>({text,click}),label:(text,control)=>({text,control}),
  sub:text=>({text}),toast:()=>{},dialogSheet:(title,form)=>{content={title,form};},
  form:(text,submit,...children)=>({text,submit,children}),
  api:async(path,body)=>{writes.push({path,body});if(response instanceof Error)throw response;return response;}};
async function stub(name,values){
  if(modules.has(name))return modules.get(name);
  const mod=new vm.SyntheticModule(Object.keys(values),function(){
    for(const [key,value] of Object.entries(values))this.setExport(key,value);
  });modules.set(name,mod);return mod;
}
async function load(file){
  const mod=new vm.SourceTextModule(readFileSync(process.argv[1]+'/'+file,'utf8'));
  await mod.link(name=>{
    if(name.endsWith('/api.js'))return stub('api',{foreignBuild:()=>false});
    if(name.endsWith('/sniffer-route.js'))return stub('sniffer',{snifferRoute:()=>null});
    if(name.endsWith('/kit.js'))return stub('kit',kit);
    if(name.endsWith('/prompt-history.js'))return stub('history',{acceptedHistory:()=>null});
    if(name.endsWith('/flows.js'))return stub('flows',{flowLine:()=>null});
    throw Error('Unexpected import '+name);
  });await mod.evaluate();return mod.namespace;
}
const apps=await load('apps.js');
for(const enabled of [true,false]){
  const sections=Object.keys(apps.APPS).flatMap(id=>apps.menuSections(id,enabled).map(row=>row[0]));
  for(const removed of ['policy','prompt-proposals','approvals'])assert(!sections.includes(removed));
  assert(sections.includes('vera-approvals'));
}
for(const key of ['templates','agents-live:templates']){
  assert.deepEqual(apps.parseRoute(key),{app:'team',section:'agents-live',
    params:{templates:true,routeKey:'agents-live'}});
}
assert.equal(apps.parseRoute('policy').section,'agents-live');
assert.equal(apps.parseRoute('prompt-proposals').section,'inbox');
assert.equal(apps.parseRoute('approvals').section,'inbox');
assert.equal(apps.parseRoute('approvals').params.routeKey,'inbox');
assert.equal(apps.parseRoute('prompt-proposals').params.routeKey,'inbox');
assert.equal(apps.parseRoute('prompt-proposals:abc').params.proposal,'abc');
assert.equal(apps.parseRoute('studio-run:run-2').params.run,'run-2');
assert.equal(apps.parseRoute('vera-approvals').section,'vera-approvals');
const {editPolicy,policyDetails}=await load('views/studio-policies.js');
const ctx={reload:async()=>{reloads++;}};
for(let i=0;i<6;i++){
  const policy={rev:i+1,role:'role-'+i,department:'dept',lead:i?'a0':null,
    sources:['queue','events'],peers:['a'+((i+1)%6)],rules:'original-'+i};
  const agent={agent_def_id:'a'+i,name:'Agent '+i,policy};
  editPolicy(ctx,agent);
  const field=content.form.children[0].control;
  assert.equal(field.value,policy.rules);
  await content.form.submit(()=>true);
  assert.equal(writes.length,i);
  field.value='updated-'+i;
  response={...policy,rev:policy.rev+1,rules:field.value};
  await content.form.submit(()=>true);
  assert.deepEqual(writes[i],{path:'studio/policy/a'+i,body:{...policy,rules:field.value}});
  assert.deepEqual(agent.policy,response);
}
assert.equal(reloads,6);
const agent={agent_def_id:'a0',name:'Agent',policy:{rev:9,role:'r',department:'d',lead:null,sources:[],peers:[],rules:'old'}};
editPolicy(ctx,agent);
const field=content.form.children[0].control;
field.value='draft';response=Error('409 conflict');
await assert.rejects(()=>content.form.submit(()=>true),/409/);
assert.equal(field.value,'draft');assert.equal(agent.policy.rev,9);
response={...agent.policy,rev:9,rules:'draft'};
await assert.rejects(()=>content.form.submit(()=>true),/Сервер не подтвердил/);
assert.equal(agent.policy.rules,'old');
const card=policyDetails(ctx,agent);
card.children.at(-1).click();
const edited=content.form.children[0].control;
edited.value='visible update';response={...agent.policy,rev:10,rules:edited.value};
await content.form.submit(()=>true);
assert.equal(card.children[1].textContent,'visible update');
"""
    result = subprocess.run([node, "--experimental-vm-modules", "--input-type=module", "-e", script, str(JS)],
                            check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_inbox_only_offers_real_pending_decisions() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    script = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
class Node {
  constructor(tag,attrs={},...children){Object.assign(this,{tag,children:[],...attrs});this.append(...children);}
  append(...children){for(const c of children){this.children.push(c);if(c && typeof c==='object')c.parentElement=this;}}
  replaceChildren(...children){this.children=[];this.append(...children);}
  remove(){const p=this.parentElement;if(p)p.children=p.children.filter(c=>c!==this);}
  get childElementCount(){return this.children.filter(c=>c instanceof Node).length;}
  get firstElementChild(){return this.children.find(c=>c instanceof Node);}
  querySelector(tag){return this.children.find(c=>c.tag===tag);}
  setAttribute(key,value){this[key]=value;}
  scrollIntoView(){}
}
const h=(...args)=>new Node(...args);
let pending=[{id:'p1',status:'pending'}],fail=false, received, reads=0;
let runs=[{id:'r1',state:'review',plan:'two-stage',title:'Handoff',index:0},
  {id:'r2',state:'done',plan:'two-stage',title:'Finished',index:1},
  {id:'r3',state:'review',plan:'architect-review',title:'Architect',index:0}];
const context=vm.createContext({setInterval:()=>1,clearInterval:()=>{},document:{hidden:false}});
async function stub(values){
  const mod=new vm.SyntheticModule(Object.keys(values),function(){
    for(const [k,v] of Object.entries(values))this.setExport(k,v);
  },{context});await mod.link(()=>{});await mod.evaluate();return mod;
}
const proposals=await stub({proposalsView:(body,ctx)=>{received=ctx;return {refresh:async()=>{},aim:()=>{}};}});
const modules={
 '../apps.js':await stub({arrive:async()=>proposals.namespace}),
 '../kit.js':await stub({h}),
 '../store.js':await stub({store:{promptProposals:async()=>{
   if(fail)throw Error('offline');return {items:pending};
 }}}),
};
const mod=new vm.SourceTextModule(readFileSync(process.argv[1]+'/views/inbox-decisions.js','utf8'),
 {context,importModuleDynamically:async()=>proposals});
await mod.link(name=>modules[name]);await mod.evaluate();
const inbox=mod.namespace.inboxDecisions({teamData:async()=>{
  reads++;
  if(fail)throw Error('offline');return {runs};
}});
await inbox.refresh();
assert.equal(reads,1);
const [proposalHost,transfers,issue]=inbox.root.children;
assert.equal(inbox.root.hidden,false);
assert.equal(proposalHost.children.length,1);
assert.equal(transfers.children.length,2);
assert.equal(transfers.children[0].children[0].href,'#studio-run:r1');
assert.equal(transfers.children[1].children[0].children[0],'Решение через Telegram · Architect');
assert.equal(received.embedded,true);
runs[0].index=1;await inbox.refresh();
assert(transfers.firstElementChild.firstElementChild.textContent.endsWith('этап 2'));
inbox.aim({proposal:'p1'});
assert.equal(proposalHost.children[0].open,'');
fail=true;await inbox.refresh();
assert(issue.textContent.includes('Не удалось'));
assert.equal(transfers.children.length,2);
fail=false;pending=[];runs=[];inbox.aim({});await inbox.refresh();
assert.equal(transfers.children.length,0);
assert.equal(proposalHost.hidden,true);
assert.equal(inbox.root.hidden,true);
inbox.destroy();
"""
    result = subprocess.run([node, "--experimental-vm-modules", "--input-type=module", "-e", script, str(JS)],
                            check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr

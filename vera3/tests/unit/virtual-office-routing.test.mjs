import {test} from 'node:test';
import assert from 'node:assert/strict';
import {corridorPath} from '../../services/dashboard/src/dashboard/console/static/js/shell/virtual-office-routing.js';

const rect=(left,top,right,bottom)=>({left,top,right,bottom});
const source=rect(20,40,120,100),target=rect(240,40,340,100);
const options={from:[100,70],to:[260,70],width:360,height:200,source,target,obstacles:[source,target]};
const distance=points=>points.slice(1).reduce((sum,p,i)=>sum+Math.abs(p[0]-points[i][0])+Math.abs(p[1]-points[i][1]),0);
const crosses=(a,b,r)=>a[0]===b[0]
  ? a[0]>r.left&&a[0]<r.right&&Math.max(a[1],b[1])>r.top&&Math.min(a[1],b[1])<r.bottom
  : a[1]>r.top&&a[1]<r.bottom&&Math.max(a[0],b[0])>r.left&&Math.min(a[0],b[0])<r.right;

test('opposing ports use a direct corridor instead of the bottom loop',()=>{
  const path=corridorPath(options);
  assert.deepEqual(path.points,[[100,70],[260,70]]);
  assert.equal(path.distance,160);
});
test('a blocked direct corridor takes the shortest legal crossover in both directions',()=>{
  const wall=rect(150,0,210,120),opts={...options,obstacles:[source,target,wall]};
  for(const [from,to,s,t] of [[opts.from,opts.to,source,target],[opts.to,opts.from,target,source]]) {
    const path=corridorPath({...opts,from,to,source:s,target:t});
    assert.equal(path.distance,260);
    assert.equal(distance(path.points),path.distance);
    assert.ok(path.points.some(p=>p[1]===120));
    for(let i=1;i<path.points.length;i++)assert.equal(crosses(path.points[i-1],path.points[i],wall),false);
  }
});
test('no corridor means no invented path through a workstation',()=>{
  assert.equal(corridorPath({...options,obstacles:[source,target,rect(150,-1,210,201)]}),null);
});
test('unrelated workstations remain obstacles and layout changes recompute the shortest path',()=>{
  for(const width of [375,768,1280,1440]) {
    const wall=rect(150,40,210,110);
    const path=corridorPath({...options,width,obstacles:[source,target,wall]});
    assert.equal(path.distance,220);
    assert.equal(distance(path.points),220);
    for(let i=1;i<path.points.length;i++)assert.ok(!crosses(path.points[i-1],path.points[i],wall));
  }
});
test('independent parallel routes do not mutate geometry or workflow records',()=>{
  const before=JSON.stringify(options);
  const result=Array.from({length:4},()=>corridorPath(options));
  assert.ok(result.every(p=>p.distance===160));
  assert.equal(JSON.stringify(options),before);
  assert.notEqual(result[0].points,result[1].points);
});
test('unattached endpoints, coincident points and invalid dimensions are explicit',()=>{
  assert.deepEqual(corridorPath({from:[10,10],to:[40,30],width:100,height:100}).distance,50);
  assert.equal(corridorPath({from:[10,10],to:[10,10],width:100,height:100}).distance,0);
  assert.equal(corridorPath({...options,width:NaN}),null);
  assert.equal(corridorPath({...options,from:[-1,70],source:null}),null);
});

test('shortest distances match an independent unit-grid oracle across varying obstacles',()=>{
  const width=20,height=15,from=[1,7],to=[19,7];
  function oracle(obstacles) {
    const queue=[[...from,0]],seen=new Set([from.join(',')]);
    for(let i=0;i<queue.length;i++) {
      const [x,y,d]=queue[i];
      if(x===to[0]&&y===to[1])return d;
      for(const p of [[x-1,y],[x+1,y],[x,y-1],[x,y+1]]) {
        if(p[0]<0||p[0]>width||p[1]<0||p[1]>height||seen.has(p.join(',')))continue;
        if(obstacles.some(r=>crosses([x,y],p,r)))continue;
        seen.add(p.join(','));queue.push([...p,d+1]);
      }
    }
    return null;
  }
  for(let i=0;i<40;i++) {
    const obstacles=[rect(4,i%8,8,8+i%7),rect(11,(i*3)%10,15,10+i%6)];
    const expected=oracle(obstacles),actual=corridorPath({from,to,width,height,obstacles});
    assert.equal(actual?.distance??null,expected,'layout '+i);
    if(actual)assert.equal(distance(actual.points),expected);
  }
});

/* Corridor graph only, independent from authoritative Office workflow and assignment state. */
function point(id){const z=zoneEls.get(id),r=z?.getBoundingClientRect(),s=scene.getBoundingClientRect();if(!r)return null;return {l:(r.left-s.left)/scale,r:(r.right-s.left)/scale,t:(r.top-s.top)/scale,b:(r.bottom-s.top)/scale,x:(r.left+r.right-2*s.left)/(2*scale),y:(r.top-s.top)/scale+21}}
const ns='http://www.w3.org/2000/svg';
function elem(type,attrs){const el=document.createElementNS(ns,type);for(const [k,v]of Object.entries(attrs))el.setAttribute(k,String(v));return el}
function makeGraph(){const m=mobile.matches,Q=point('queue'),IP=point('in'),DP=point('dispatch'),PM=point('pm');
const lowerTop=Math.min(...[...layout.left,...layout.mid,...layout.right].map(x=>point(x).t));
const topY=m?IP.y:(Math.max(IP.b,DP.b,PM.b)+lowerTop)/2,low=Math.max(...[...layout.left,...layout.mid,...layout.right].map(x=>point(x).b));
const sceneBottom=scene.getBoundingClientRect().height/scale,L=m?12:(point('ask').r+Q.l)/2,R=m?12:(Q.r+point('wait').l)/2,botY=Math.min(sceneBottom-20,low+16);
const G={nodes:new Map(),adj:new Map(),edges:[],ports:{},L,R,topY,botY,m};
const add=(key,x,y)=>{if(!G.nodes.has(key)){G.nodes.set(key,{x,y});G.adj.set(key,[])}return key};
const link=(a,b,cls='rail')=>{if(a===b)return;let x=G.nodes.get(a),y=G.nodes.get(b);if(!x||!y)return;let w=Math.max(.001,Math.abs(x.x-y.x)+Math.abs(x.y-y.y));G.adj.get(a).push([b,w]);G.adj.get(b).push([a,w]);G.edges.push({a,b,cls,w})};
const round=x=>Math.round(x*10)/10,keys={L:new Set(),R:new Set()};
function rail(side,y){y=round(y);keys[side].add(y);return add(side+':'+y,side==='L'?L:R,y)}
function attach(id,side,x,y){y=round(y);let a=add('port:'+id+':'+side,x,y),b=rail(side,y);link(a,b,'tap');(G.ports[id]??=[]).push(a)}
if(m){for(const n of baseNodes){let p=point(n.id);attach(n.id,'L',p.l,p.y)}}
else{
 const T=new Map(),topNode=x=>{x=round(x);let k=add('T:'+x,x,topY);T.set(x,k);return k};
 for(const id of layout.top){let p=point(id),a=add('port:'+id+':T',round(p.x),p.b);link(a,topNode(p.x),'tap');G.ports[id]=[a]}
 link(topNode(L),rail('L',topY),'cross');link(topNode(R),rail('R',topY),'cross');
 let xs=[...T.keys()].sort((a,b)=>a-b);for(let i=1;i<xs.length;i++)link(T.get(xs[i-1]),T.get(xs[i]),'rail');
 for(const id of layout.left){let p=point(id);attach(id,'L',p.r,p.y)}
 for(const id of layout.right){let p=point(id);attach(id,'R',p.l,p.y)}
 for(const id of layout.mid){let p=point(id);attach(id,'L',p.l,p.y);attach(id,'R',p.r,p.y)}
 const center=layout.mid.map(point);for(let i=0;i<center.length-1;i++){let gap=center[i+1].t-center[i].b;if(gap>=15){let y=(center[i+1].t+center[i].b)/2;link(rail('L',y),rail('R',y),'cross')}}
 link(rail('L',botY),rail('R',botY),'cross');
}
for(const side of (m?['L']:['L','R'])){let yy=[...keys[side]].sort((a,b)=>a-b);for(let i=1;i<yy.length;i++)link(side+':'+yy[i-1],side+':'+yy[i],'rail')}
return G}
function shortest(G,from,to){const starts=G.ports[from]||[],ends=new Set(G.ports[to]||[]);if(!starts.length||!ends.size||from===to)return null;let dist=new Map(),prev=new Map(),open=new Set(G.nodes.keys());for(const s of starts)dist.set(s,0);let hit=null;
while(open.size){let u=null,best=Infinity;for(let k of open){let v=dist.get(k)??Infinity;if(v<best){u=k;best=v}}if(u===null)break;open.delete(u);if(ends.has(u)){hit=u;break}for(const [v,w]of G.adj.get(u)){if(!open.has(v))continue;let nd=best+w;if(nd<(dist.get(v)??Infinity)){dist.set(v,nd);prev.set(v,u)}}}
if(!hit)return null;let keys=[hit],u=hit;while(prev.has(u)){u=prev.get(u);keys.unshift(u)}return {points:keys.map(k=>G.nodes.get(k)),keys,distance:dist.get(hit)}}
function pathOf(pts){return pts.map((p,i)=>(i?'L':'M')+p.x+' '+p.y).join(' ')}
function route(from,to){if(!geometry)return '';if(from===to){let k=geometry.ports[from]?.[0],p=geometry.nodes.get(k);return p?pathOf([p,{x:p.x,y:p.y-6},p]):''}let s=shortest(geometry,from,to);return s?pathOf(s.points):''}
function draw(){if(!scene.isConnected)return;let rect=scene.getBoundingClientRect();E('wires').setAttribute('viewBox','0 0 '+rect.width/scale+' '+rect.height/scale);geometry=makeGraph();let G=geometry,paths=[];
for(const e of G.edges){let a=G.nodes.get(e.a),b=G.nodes.get(e.b);paths.push(elem('path',{d:pathOf([a,b]),fill:'none',stroke:e.cls==='cross'?'#588d84':e.cls==='tap'?'#5c8b83':'#70b1a3','stroke-width':e.cls==='rail'?1.8:1.25,'stroke-opacity':e.cls==='cross'?.8:1,'stroke-dasharray':e.cls==='cross'?'4 2':'none'}))}
for(const ports of Object.values(G.ports))for(const key of ports){let p=G.nodes.get(key);paths.push(elem('circle',{cx:p.x,cy:p.y,r:3.1,stroke:'#8cd4c7','stroke-width':1.2,fill:'#142f36'}))}
E('base').replaceChildren(...paths);let back=shortest(G,'ci','dev');if(back)E('base').append(elem('path',{d:pathOf(back.points),fill:'none',stroke:'#d08d72','stroke-width':1.25,'stroke-opacity':.75,'stroke-dasharray':'3 4','marker-end':'url(#backArrow)'}));
let a=G.nodes.get(G.ports.dev[0]),b=G.nodes.get(G.ports.special[0]),allpairs=0;for(let n of baseNodes)for(let k of baseNodes)if(n.id!==k.id&&shortest(G,n.id,k.id))allpairs++;
scene.dataset.routes=JSON.stringify({edges:G.edges.length,ports:Object.values(G.ports).flat().length,crossovers:G.edges.filter(e=>e.cls==='cross').length,reachablePairs:allpairs,back:Math.round(back?.distance||0),devSpecial:Math.round(shortest(G,'dev','special')?.distance||0),devSpecialViaBottom:Math.round(Math.abs(a.y-G.botY)+Math.abs(b.y-G.botY)+Math.abs(G.R-G.L)+Math.abs(a.x-G.L)+Math.abs(b.x-G.R))});}

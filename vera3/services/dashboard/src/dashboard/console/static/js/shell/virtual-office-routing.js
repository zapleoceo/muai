/** Кратчайшая геометрия между подтверждёнными концами; стадии и держатели здесь не меняются. */
import { localRect } from "./virtual-office-geometry.js";

const inside = ([x,y], r) => x > r.left && x < r.right && y > r.top && y < r.bottom;
const length = (a,b) => Math.abs(a[0]-b[0])+Math.abs(a[1]-b[1]);
const clear = (a,b,rects) => !rects.some(r => a[0]===b[0]
  ? a[0]>r.left && a[0]<r.right && Math.max(a[1],b[1])>r.top && Math.min(a[1],b[1])<r.bottom
  : a[1]>r.top && a[1]<r.bottom && Math.max(a[0],b[0])>r.left && Math.min(a[0],b[0])<r.right);
const clamp = (x,lo,hi) => Math.max(lo,Math.min(hi,x));

function ports(p,r) {
  return r ? [[clamp(p[0],r.left,r.right),r.top],[r.right,clamp(p[1],r.top,r.bottom)],
    [clamp(p[0],r.left,r.right),r.bottom],[r.left,clamp(p[1],r.top,r.bottom)]] : [p];
}

function heap() {
  const values=[];
  return {
    push(item) {
      values.push(item);
      let i=values.length-1;
      while(i>0) {
        const parent=(i-1)>>1;
        if(values[parent][0]<=item[0])break;
        values[i]=values[parent];i=parent;
      }
      values[i]=item;
    },
    pop() {
      const first=values[0], last=values.pop();
      if(values.length) {
        let i=0;
        while(i*2+1<values.length) {
          let child=i*2+1;
          if(child+1<values.length && values[child+1][0]<values[child][0])child++;
          if(last[0]<=values[child][0])break;
          values[i]=values[child];i=child;
        }
        values[i]=last;
      }
      return first;
    },
    get size() {return values.length;},
  };
}

/** Прямоугольники уже включают запас для пакета; порт пересекает только собственное рабочее место. */
export function corridorPath({from,to,obstacles=[],source=null,target=null,width,height}) {
  if(![...from,...to,width,height].every(Number.isFinite)||width<=0||height<=0)return null;
  const bounds=p=>p[0]>=0&&p[0]<=width&&p[1]>=0&&p[1]<=height;
  if(!bounds(from)||!bounds(to))return null;
  const eligible=(p,own,anchor)=>bounds(p)&&clear(anchor,p,obstacles.filter(r=>r!==own));
  const starts=ports(from,source).filter(p=>eligible(p,source,from));
  const ends=ports(to,target).filter(p=>eligible(p,target,to));
  if(!starts.length||!ends.length)return null;
  const xs=[...new Set([0,width,...starts.map(p=>p[0]),...ends.map(p=>p[0]),
    ...obstacles.flatMap(r=>[r.left,r.right])])].filter(x=>x>=0&&x<=width).sort((a,b)=>a-b);
  const ys=[...new Set([0,height,...starts.map(p=>p[1]),...ends.map(p=>p[1]),
    ...obstacles.flatMap(r=>[r.top,r.bottom])])].filter(y=>y>=0&&y<=height).sort((a,b)=>a-b);
  const id=(x,y)=>y*xs.length+x, coord=n=>[xs[n%xs.length],ys[Math.floor(n/xs.length)]];
  const index=p=>id(xs.indexOf(p[0]),ys.indexOf(p[1]));
  const endIds=new Set(ends.map(index)), blocked=new Set(), dist=new Map(), prev=new Map(), queue=heap();
  for(let y=0;y<ys.length;y++)for(let x=0;x<xs.length;x++)
    if(obstacles.some(r=>inside([xs[x],ys[y]],r)))blocked.add(id(x,y));
  for(const p of starts)if(!blocked.has(index(p))) {
    const n=index(p), cost=length(from,p);
    dist.set(n,cost);queue.push([cost,n]);
  }
  let hit=null,best=Infinity;
  while(queue.size) {
    const [cost,n]=queue.pop();
    if(cost!==dist.get(n)||cost>=best)continue;
    const a=coord(n),x=n%xs.length,y=Math.floor(n/xs.length);
    if(endIds.has(n)&&cost+length(a,to)<best){hit=n;best=cost+length(a,to);}
    for(const [nx,ny] of [[x-1,y],[x+1,y],[x,y-1],[x,y+1]]) {
      if(nx<0||nx>=xs.length||ny<0||ny>=ys.length)continue;
      const next=id(nx,ny),b=coord(next),candidate=cost+length(a,b);
      if(blocked.has(next)||candidate>=(dist.get(next)??Infinity)||!clear(a,b,obstacles))continue;
      dist.set(next,candidate);prev.set(next,n);queue.push([candidate,next]);
    }
  }
  if(hit===null)return null;
  const path=[coord(hit)];
  while(prev.has(hit)){hit=prev.get(hit);path.unshift(coord(hit));}
  path.unshift(from);path.push(to);
  const points=[];
  for(const p of path) {
    if(points.length&&length(points.at(-1),p)===0)continue;
    const a=points.at(-2),b=points.at(-1);
    if(a&&((a[0]===b[0]&&b[0]===p[0])||(a[1]===b[1]&&b[1]===p[1])))points.pop();
    points.push(p);
  }
  return {points,distance:best};
}

/** Координаты текущей сцены, без сохранения DOM или данных карточки. Нет прохода — нет выдуманного обхода. */
export function sceneCorridor(scene,box,from,to,source,target) {
  const host=n=>n.closest('.vo-place')??n.closest('[data-seat]')??n;
  const start=host(source),end=host(target),nodes=new Set([start,end,
    ...scene.querySelectorAll('.vo-place, [data-seat], .vo-hall > h3, .vo-service > h3, .vo-group-title')]);
  const rects=new Map();
  for(const n of nodes) {
    if(!n||[...nodes].some(parent=>parent&&parent!==n&&parent.contains(n)))continue;
    const r=localRect(n,box);
    if(!r.width||!r.height)continue;
    const margin=n.hasAttribute?.("data-compact")?2:n.matches?.(".vo-desks > li[data-seat]")?5:8;
    rects.set(n,{left:r.left-margin,right:r.right+margin,
      top:r.top-margin,bottom:r.bottom+margin});
  }
  return corridorPath({from,to,source:rects.get(start),target:rects.get(end),
    obstacles:[...rects.values()],width:box.width,height:box.height});
}

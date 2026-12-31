/* Изолированная композиция: нет сетевых запросов, реальных карточек или движений. */
const floor=document.querySelector('#floor'),desks=document.querySelector('#desks');
const count=document.querySelector('#count'),state=document.querySelector('#state');
const ns='http://www.w3.org/2000/svg';
function render(){
  const n=Number(count.value),offline=state.value==='offline',available=offline?Math.max(0,n-2):n;
  desks.replaceChildren();
  for(let i=0;i<available;i++){
    const desk=document.createElement('article');desk.className='desk';desk.dataset.state=state.value;
    const status=document.createElement('span');status.className='status';status.textContent=({idle:'Доступен',work:'Работает',offline:'Доступен',unknown:'Нет данных'})[state.value];
    const device=document.createElement('div');device.className='device '+(['claude','codex','rack codex',''][i%4]);device.setAttribute('aria-hidden','true');
    const mark=document.createElement('span');mark.textContent='';device.append(mark);
    const name=document.createElement('strong');name.textContent=['Acer','Asus','Сервер','Среда неизвестна'][i%4];
    const note=document.createElement('small');note.textContent='Иллюстрация места';desk.append(status,device,name,note);desks.append(desk);
  }
  document.querySelector('#population').textContent=available+' мест';
  document.querySelector('#empty').hidden=available>0;
  document.querySelector('#unavailable').hidden=!offline||n===0;
  document.querySelector('#unavailable-count').textContent=Math.min(2,n);
  document.querySelector('#waiting').textContent=offline?'Включая незавершённые у недоступных':'До назначения';
  requestAnimationFrame(route);
}
function route(){
  const base=floor.getBoundingClientRect(),group=document.querySelector('#route g');group.replaceChildren();
  const rect=id=>{const r=document.getElementById(id).getBoundingClientRect();return {x:r.x-base.x,y:r.y-base.y,w:r.width,h:r.height};};
  const link=points=>{const path=document.createElementNS(ns,'path');path.setAttribute('d',points);group.append(path);};
  const ids=['entry','dispatch','pm','queue','development','release','result'];
  for(let i=1;i<ids.length;i++){
    const a=rect(ids[i-1]),b=rect(ids[i]);
    if(Math.abs(a.y-b.y)<3){
      const forward=b.x>a.x,sx=forward?a.x+a.w:a.x,ex=forward?b.x:b.x+b.w;
      link(`M ${sx} ${a.y+a.h/2} H ${ex}`);
    }else{
      const x=Math.min(a.x+a.w/2,b.x+b.w/2),sy=a.y+a.h,ey=b.y,my=(sy+ey)/2;
      link(`M ${a.x+a.w/2} ${sy} V ${my} H ${x} V ${ey}`);
    }
  }
  const room=rect('development');
  const seats=[...desks.children].map(node=>node.getBoundingClientRect());
  const rows=[...new Set(seats.map(r=>r.top-base.top-18))];
  const last=rows.at(-1)??room.y+room.h/2;
  const previous=rect('queue'),entryX=Math.min(previous.x+previous.w/2,room.x+room.w/2);
  link(`M ${entryX} ${room.y} V ${room.y+7} H ${room.x+7} V ${room.y+room.h-7} H ${room.x+room.w/2} V ${room.y+room.h}`);
  for(const y of rows)link(`M ${room.x+7} ${y} H ${room.x+room.w-7}`);
  if(!rows.length)link(`M ${room.x+7} ${last} H ${room.x+room.w-7}`);
}
count.addEventListener('change',render);state.addEventListener('change',render);
document.querySelector('#dark').addEventListener('change',event=>document.body.classList.toggle('dark',event.target.checked));
new ResizeObserver(route).observe(floor);render();

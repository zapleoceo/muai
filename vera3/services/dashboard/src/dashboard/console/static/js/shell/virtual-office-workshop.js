/** Места сотрудников и лотки. Данные — один снимок уже загруженных источников. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { roleAvatar } from "../portraits.js";
import { officeDesks, deskTracker } from "./virtual-office-desks.js";
import { officeCourier } from "./virtual-office-courier.js";
import { PLAIN } from "./virtual-office-zones.js";

const STATION = {pm:"pm", otk:"check", finance:"finance"};
const states = {work:"За работой", free:"Спит", waiting:"Ожидает", unknown:"Нет данных"};
const ACTIVE = new Set(["work","working","busy","active"]);
const keyOf = id => STATION[id] ?? "role:" + id;

function tray(at, items = []) {
  const n = items[0]?.task_number;
  return h("span", {"data-tray":at}, items.length ? h("i", {
    "data-folder":Number.isInteger(n) ? String(n) : "", "data-depth":Math.min(3, items.length),
  }, Number.isInteger(n) ? "№" + n : "") : null);
}

function furniture(seat, mode, stack, actor) {
  const cast={editor:1, secretary:0, translator:2, investigator:3, analyst:2, transcriber:0};
  const tint = cast[actor] ?? Array.from(actor || seat).reduce((n,c) => (n*31 + c.codePointAt(0)) % 1009,0) % 4;
  return h("span",{class:"vo-bench","aria-hidden":"true","data-mode":mode,"data-actor":tint},
    h("span",{class:"vo-rig"}), tray("in",stack?.inbox), tray("out",stack?.outbox),
    tray("work",stack?.opened));
}

function specialty(role, trays) {
  const action = role.action || states[role.state];
  const status = role.last?.status;
  const time = role.last?.at && when(role.last.at);
  const label = role.running.length > 1 ? " ×" + role.running.length : "";
  const details = h("details", {class:"vo-role", "data-key":role.seat,"data-seat":role.seat,"data-state":role.state,"data-compact":role.state!=="work" ? "" : null},
    h("summary",{"aria-label":role.name + ", " + action},roleAvatar(role.id),h("b",{},role.name),
      h("span",{class:"vo-doing",title:action},action + label),
      furniture(role.seat,role.state,trays.get(role.seat),role.id)),
    h("div",{class:"vo-job-info"},h("strong",{},role.name),
      h("div",{},action), role.running.length ? h("div",{},"В работе · " + role.running.length) : null,
      role.queued.length ? h("div",{},"В очереди · " + role.queued.length) : null,
      role.last ? h("div",{},[status==="error"?"Ошибка":status==="cancelled"?"Отменено":"Завершено",time,role.last.action].filter(Boolean).join(" · ")) : null));
  return details;
}

/** Рабочее место добавляется к существующей кнопке, сохраняются фокус, счётчики и открытие карточек. */
export function arrangeStudio(nodes, desks) {
  const sessions=new Map(desks.sessions.map(s=>[s.seat,s]));
  const roles=new Map(desks.roles.map(r=>[keyOf(r.id),r]));
  const seen=new Set();
  for(const root of nodes) {
    for (const cell of [...(root.matches("[data-seat]")?[root]:[]), ...root.querySelectorAll("[data-seat]")]) {
      const seat=cell.dataset.seat, session=sessions.get(seat), role=roles.get(seat);
      const node=cell.querySelector(".vo-person")??cell;
      const state=node.dataset.state;
      const stack=desks.trays.get(seat);
      seen.add(seat);
      if(PLAIN.has(seat))continue;
      if(["in","queue","out"].includes(seat)) {
        const target=cell.querySelector(".vo-furniture")??cell;
        node.classList.add("vo-equipped");
        target.prepend(h("span",{class:"vo-bench","aria-hidden":"true","data-depot":seat},
          tray("in",stack?.inbox),tray("out",stack?.outbox),tray("work",stack?.opened)));
        continue;
      }
      const active=!!stack?.opened.length||ACTIVE.has(state)||ACTIVE.has(role?.state)||ACTIVE.has(session?.state);
      const words=[...node.querySelectorAll(".vo-word")];
      for(const word of words)if(word.textContent==="пока без работы")word.remove();
      const asleep=!active && (session ? session.sleeping : role ? role.sleeping && state==="free" : false);
      const mode=active?"work":asleep?"free":role?.state==="waiting"?"waiting":"unknown";
      const face=furniture(seat,mode,stack);
      node.classList.add("vo-equipped");
      if(node.matches(".vo-person")) {
        const table=node.querySelector(".vo-table");
        if(table)table.prepend(face);
        else node.append(face);
      } else {
        const anchor=cell.querySelector(".vo-furniture")??node;
        anchor.prepend(face);
      }
      const caption=role?.action || (asleep ? "Спит" : active && !session ? "Работает" : "");
      if(caption)node.append(h("span",{class:"vo-activity-label"},caption));
    }
  }
  const extra=desks.roles.filter(r=>!seen.has(keyOf(r.id)) && (r.id!=="developer"||r.running.length||r.queued.length));
  const service=nodes.find(n=>n.dataset.zone==="special")??nodes.map(n=>n.querySelector('[data-zone="special"]')).find(Boolean);
  if(extra.length&&service)service.append(h("section",{class:"vo-atelier","data-key":"atelier","aria-label":"Сотрудники Студии"},
    ...extra.map(role=>specialty(role,desks.trays))));
  return nodes;
}

export function workshop(floor,{shown,news,media}) {
  const tracker=deskTracker(), playing=new Map();
  function pose(key,action) {
    if(media.matches||!shown())return;
    const target=key.startsWith("role:")?keyOf(key.slice(5)):key;
    const seat=floor.querySelector('[data-seat="'+CSS.escape(target)+'"]');
    const port=seat?.querySelector('[data-tray="'+(action==="in"?"in":action==="out"?"out":"work")+'"]');
    const mark=port?.getClientRects().length?port:seat?.querySelector(".portrait");
    if(!mark?.getClientRects().length)return;
    playing.get(mark)?.cancel();
    const run=mark.animate([{filter:"brightness(1)"},{filter:"brightness(1.8)"},{filter:"brightness(1)"}],
      {duration:action==="arrive"?960:620,easing:"ease-out"});
    playing.set(mark,run);
    run.oncancel=run.onfinish=()=>{if(playing.get(mark)===run)playing.delete(mark);};
  }
  const mail=officeCourier(floor,{shown,news:line=>{news.textContent=line;},onPose:pose});
  function stop() {
    mail.stop();tracker.reset();
    for(const a of playing.values())a.cancel();
    playing.clear();
  }
  return {
    layer:mail.layer, stop,
    snapshot:(s,now)=>officeDesks({activity:s.safeData("activity"),board:s.safeData("board"),
      overview:s.safeData("overview"),people:s.people},now),
    update(model,now){
      if(!shown()||media.matches||document.hidden){stop();return;}
      const {runs,arrivals}=tracker.next(model,now);
      mail.update(model.events,now);
      for(const p of arrivals)pose(p.seat,"arrive");
      for(const run of runs.slice().reverse())for (const seat of run.seats) pose(seat,run.kind==="started"?"work":"done");
    },
    destroy(){stop();mail.destroy();},
  };
}

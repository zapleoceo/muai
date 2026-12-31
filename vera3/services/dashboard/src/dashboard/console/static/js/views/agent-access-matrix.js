/** Compact, editable access matrix. Uses the same subject, connector, revision and write controller as the detail view. */
import { h } from "../dom.js";
import { GROUPS, accessOf, stateOf } from "./agent-access-model.js";

const healthId = connector => connector.state === "ok" ? null : "aa-matrix-health-"+encodeURIComponent(connector.id);

function cell(model, subject, connector, busy, set) {
  const access = accessOf(model, subject, connector), on = access.level !== "none";
  const pair = connector.title + " · " + subject.label;
  const status = [access.how, access.why, stateOf(connector)[0]].filter(Boolean).join(" · ");
  const toggle = (key, label, checked, action) => h("button", {type:"button", role:"switch", class:"aa-matrix-switch",
    "data-key":key, "aria-checked":String(checked), "aria-disabled":busy?"true":null,
    "aria-label":label+" · "+pair, "aria-describedby":healthId(connector), title:label+" · "+pair+(status?" · "+status:""),
    onclick:()=>{if(!busy)action();}}, key==="write"?(checked?"Зап. ✓":"Зап. —"):
      connector.separate_write&&subject.kind==="client"?(checked?"Чт. ✓":"Чт. —"):checked?(access.level==="write"?"Чт. + зап.":"Есть"):"Нет");
  return h("td", {"data-key":subject.key, "data-level":access.unknown?"unknown":access.level, title:status||null},
    access.change ? h("div",{class:"aa-matrix-cell"},
      toggle("read","Доступ",on,()=>set(subject,connector,on?"none":"read")),
      on && connector.separate_write && subject.kind==="client" && toggle("write","Чтение и запись",access.level==="write",
        ()=>set(subject,connector,access.level==="write"?"read":"write")))
      : h("span",{class:"aa-matrix-fixed","aria-label":pair+" · "+(access.why||"Недоступно"),"aria-describedby":healthId(connector)},access.unknown?"Неизвестно":on?(access.level==="write"?"Чт. + зап.":"Есть"):"—"),
    access.how && h("span",{class:"aa-matrix-inherited",title:access.how,"aria-label":access.how},access.via==="all"?"Все":access.via==="project"?"Проект":access.via==="role"?"Роль":access.how));
}

export function matrixGrid(model, term, connectorFilter, busy, set, manage) {
  const norm = s => String(s||"").toLocaleLowerCase("ru");
  const words = norm(term).trim(), filter = norm(connectorFilter).trim();
  const groups = GROUPS.map(([kind,title])=>({kind,title,
    agents:model.subjects.filter(s=>s.kind===kind&&!s.parent&&norm(s.label).includes(words))})).filter(g=>g.agents.length);
  const agents = groups.flatMap(g=>g.agents);
  const rows = model.categories.flatMap(group=>group.connectors
    .filter(c=>norm([group.title,c.title,c.id].join(" ")).includes(filter))
    .map(c=>{
      const [status,tone]=stateOf(c), id=healthId(c);
      return h("tr",{"data-key":c.id},h("th",{scope:"row",title:c.id+" · "+status},
        group.title&&h("small",{},group.title),c.title,
        id&&h("small",{class:"aa-matrix-health",id,"data-warn":String(tone==="warn")},status)),
        ...agents.map(s=>cell(model,s,c,busy,set)));
    }));
  if (!agents.length || !rows.length) return h("p",{class:"muted"},"Нет совпадений.");
  const header = h("thead",{},h("tr",{},h("th",{scope:"col",rowSpan:2},"Коннектор"),
    ...groups.map(g=>h("th",{scope:"colgroup","data-key":g.kind,colSpan:g.agents.length},g.title+" · "+g.agents.length))),
    h("tr",{},...agents.map(s=>h("th",{scope:"col","data-key":s.key},
      h("button",{type:"button",class:"aa-matrix-agent",onclick:()=>manage(s)},s.label),
      s.kind==="client"&&!s.enabled&&h("small",{},"Выключен")))));
  return h("div",{class:"aa-matrix-scroll",tabIndex:0,"aria-label":"Таблица доступов к коннекторам"},
    h("table",{class:"aa-matrix"},header,h("tbody",{},...rows)));
}

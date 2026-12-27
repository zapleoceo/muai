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
      connector.separate_write&&subject.kind==="client"?(checked?"Чт. ✓":"Чт. —"):checked?"Есть":"Нет");
  return h("td", {"data-key":connector.id, "data-level":access.level, title:status||null},
    access.change ? h("div",{class:"aa-matrix-cell"},
      toggle("read","Доступ",on,()=>set(subject,connector,on?"none":"read")),
      on && connector.separate_write && subject.kind==="client" && toggle("write","Чтение и запись",access.level==="write",
        ()=>set(subject,connector,access.level==="write"?"read":"write")))
      : h("span",{class:"aa-matrix-fixed","aria-label":pair+" · "+(access.why||"Недоступно"),"aria-describedby":healthId(connector)},access.unknown?"Неизвестно":on?"Есть":"—"),
    access.how && h("span",{class:"aa-matrix-inherited",title:access.how,"aria-label":access.how},"↳"));
}

export function matrixGrid(model, term, connectorFilter, busy, set, manage) {
  const norm = s => String(s||"").toLocaleLowerCase("ru");
  const words = norm(term).trim(), filter = norm(connectorFilter).trim();
  const connectors = model.connectors.filter(c=>norm(c.title+" "+c.id).includes(filter));
  const groups = GROUPS.map(([kind,title])=>({kind,title,rows:model.subjects.filter(s=>s.kind===kind&&norm(s.label).includes(words))}))
    .filter(g=>g.rows.length);
  if (!groups.length || !connectors.length) return h("p",{class:"muted"},"Нет совпадений.");
  const header = h("thead",{},h("tr",{},h("th",{scope:"col"},"Агент"),
    ...connectors.map(c=>{
      const [status,tone]=stateOf(c), id=healthId(c);
      return h("th",{scope:"col","data-key":c.id,title:c.id+" · "+status},c.title,
        id && h("small",{class:"aa-matrix-health",id,"data-warn":String(tone==="warn")},status));
    })));
  const bodies = groups.map(g=>{
    const rows = g.rows.map(s=>h("tr",{"data-key":s.key},h("th",{scope:"row"},
      h("button",{type:"button",class:"aa-matrix-agent",onclick:()=>manage(s)},s.label),
      s.kind==="client"&&!s.enabled&&h("small",{},"Выключен")),
      ...connectors.map(c=>cell(model,s,c,busy,set))));
    return h("tbody",{"data-key":g.kind},h("tr",{class:"aa-matrix-group"},
      h("th",{scope:"rowgroup",colSpan:connectors.length+1},g.title+" · "+g.rows.length)),...rows);
  });
  return h("div",{class:"aa-matrix-scroll",tabIndex:0,"aria-label":"Таблица доступов к коннекторам"},
    h("table",{class:"aa-matrix"},header,...bodies));
}

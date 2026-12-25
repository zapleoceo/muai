/** Presentation groups only. Registration references remain the sole addresses for events. */
import { h } from "../dom.js";
import { parseUtc, when } from "../format.js";
import { presenceWord } from "./agent-presence.js";

const providers = new Map([
  ["openai","OpenAI"],["codex","OpenAI"],["chatgpt","OpenAI"],
  ["anthropic","Claude"],["claude","Claude"],["claude-code","Claude"],
]);

function family(person) {
  const name = providers.get(person.account?.provider?.trim().toLowerCase());
  if (name) return name;
  const model=person.model || "";
  if (/^(gpt|codex|o[134])\b/i.test(model)) return "OpenAI";
  if (/^(claude|sonnet|opus|haiku)\b/i.test(model)) return "Claude";
  return "Другие";
}

export function accountView(account) {
  if (!account) return null;
  const raw = account.label?.trim() || "";
  // Never use account keys as captions, DOM attributes or fallback labels.
  const valid = !/(?:^|\s)(?:sk-|gh[pousr]_|github_pat_|bearer\b|token\b|password\b)|[a-z0-9_-]{36,}/i.test(raw) &&
    (/^[\p{L}\d._%+-]+@[\p{L}\d.-]+\.[\p{L}]{2,}$/u.test(raw) || /^[\p{L}\d ._-]{1,48}$/u.test(raw));
  const label = valid && !/^(unknown|none|неизвестно)$/i.test(raw) ? raw : null;
  const provider = providers.has(account.provider?.trim().toLowerCase()) ? account.provider.trim() : null;
  const latest = new Map();
  for (const w of account.windows || []) {
    const key = /^(7d|week|weekly|168h)$/i.test(w.window) ? "Неделя" : w.window;
    const previous = latest.get(key);
    const time = value => +parseUtc(value.measured_at) || 0;
    if (!previous || time(w)>time(previous)) latest.set(key,{...w,window:key});
  }
  return {...account,label,provider,windows:[...latest.values()]};
}

export function developmentGroups(people) {
  const groups = new Map();
  for (const actor of people) {
    const p = actor.person, a = p.account;
    const key = a?.provider && a.label && a.key!==null
      ? JSON.stringify([a.provider.toLowerCase(),a.label,a.key])
      : a?.broker_account && a.key ? JSON.stringify(["broker",a.key]) : actor.id;
    if (!groups.has(key)) groups.set(key,{family:family(p),account:a,members:[]});
    groups.get(key).members.push(actor);
  }
  const order = ["OpenAI","Claude","Другие"];
  return [...groups.values()].sort((a,b)=>order.indexOf(a.family)-order.indexOf(b.family) ||
    (a.account?.label || "").localeCompare(b.account?.label || "","ru"));
}

const REQUIRED = {model:"модель",hardware:"компьютер",account:"аккаунт",limits:"лимиты"};
export function missingLine(person) {
  const missing = (person.passport_missing || []).map(k=>REQUIRED[k] || k).join(", ");
  return missing ? h("small",{class:"ag-incomplete"},"Не заполнено: "+missing) : null;
}

export function limits(account) {
  return (account?.windows || []).map(w=>{
    const left = w.percent_used == null ? null : Math.min(100,Math.max(0,100-Math.round(w.percent_used)));
    const message = left===null ? "остаток неизвестен" : "осталось "+left+"%";
    return h("span",{class:"am-quota","data-low":left!=null && left<=15 ? "true" : null,
      title:w.window+" · "+message+(w.resets_at ? " · сброс "+when(w.resets_at) : "")},
      h("span",{},w.window), left!==null && h("progress",{max:100,value:left,"aria-label":w.window+" · остаток"}),
      h("small",{},message));
  });
}

export function accountMap(nodes, make) {
  const [center,...members] = nodes;
  const groups = developmentGroups(members.filter(a=>a.person));
  const other = members.filter(a=>!a.person);
  const tiles = list=>h("div",{class:"am-cluster-nodes"},...list.map(a=>{
    const node = make(a), p=a.person;
    if (p) {
      const tasks = p.cards_in_work ? "В работе · "+p.cards_in_work :
        p.status==="quota" ? "Пауза по квоте" : presenceWord(p);
      node.append(h("small",{},[p.model,p.machine || p.runtime].filter(Boolean).join(" · ") || "Нет данных об устройстве"),
        h("small",{class:"am-occupation"},tasks));
    }
    return node;
  }));
  return [make(center),...groups.map(({family,account,members})=>{
    const label=account?.label || (account?.broker_account && "Брокер · "+account.broker_account)
      || "Аккаунт не подтверждён";
    return h("section",{class:"am-cluster","data-family":family,"data-key":"cluster:"+members[0].id,
      "aria-label":family+" · "+label},
      h("div",{class:"am-account-head"},h("strong",{},family),h("span",{},label)),
      account?.windows?.length ? h("div",{class:"am-limits"},...limits(account)) : null,
      tiles(members));
  }), ...(other.length ? [h("section",{class:"am-cluster","data-key":"profiles"},
    h("strong",{},"Настройки и профили"),tiles(other))] : [])];
}

export function accountGeometry(stage, nodes) {
  const base=stage.getBoundingClientRect();
  return new Map(nodes.map(node=>{
    const box=node.querySelector(".am-node-icon").getBoundingClientRect();
    return [node.dataset.node,{x:box.left-base.left+box.width/2,y:box.top-base.top+box.height/2,r:box.width/2}];
  }));
}

/**
 * Расчёты экрана Финансов без DOM: высота столбцов, отборы журнала, предварительные суммы, сборка записи из формы,
 * страницы предложений и история с кандидатами. Состояние экрана приходит аргументом, своего здесь нет.
 */
import { kinds, personal, plans, stopped } from "./finance-words.js";

/** Запись относится к валюте экрана, если в ней списание или зачисление. */
export const inCurrency = code => r => r.currency===code || r.target_currency===code;
/** Ни одной подтверждённой суммы и ни одного остатка: экран берёт валюту первого предложения. */
export const emptyBook = data => !Object.keys(data.summaries).length && !Object.keys(data.balances?.currencies||{}).length;
/** Валюты выбора ручного журнала: остатки, сводки, архив, предложения и выбранная. */
export const currencies = (data, drafts, code) => [...new Set([...Object.keys(data.balances?.currencies||{}),
  ...Object.keys(data.summaries),...data.archived.map(r=>r.currency),...(drafts||[]).map(r=>r.currency),code])];

/** Наибольший доход или расход строк, не меньше 0,01: от него считается высота столбцов. */
export const peak = rows => Math.max(0.01, ...rows.flatMap(r=>[Math.abs(Number(r.income)),Math.abs(Number(r.expense))]));
/** Высота столбца в процентах, не ниже `least`. */
export const height = (value, max, least) => Math.max(least,100*Math.abs(Number(value))/max)+"%";
export const daysIn = month => {
  const [y,m] = month.split("-").map(Number);
  return new Date(y,m,0).getDate();
};

/** Записи журнала по отборам; `jump` — переход с обзора: месяц, категория или источник дохода. */
export function bookEntries(rows, {kind, category, personalOnly, search, jump, month}) {
  const q=search.toLocaleLowerCase().trim();
  return rows.filter(r=>r.kind!=="budget"&&(!kind||r.kind===kind)&&
    (!jump||(["expense","income","refund","bill"].includes(r.kind)&&(r.settled||r.day).startsWith(month)&&
      (!jump.category||(["expense","bill","refund"].includes(r.kind)&&(r.category||"Без категории").toLowerCase()===jump.category.toLowerCase()))&&
      (!jump.origin||(r.purpose||r.title)===jump.origin)))&&
    (!category||r.category===category)&&(!personalOnly||((personal(r)&&
    (!plans.includes(r.kind)||!!r.settled))===(personalOnly==="yes")))&&[r.title,r.account,r.target,r.category,r.source,kinds[r.kind]]
    .join(" ").toLocaleLowerCase().includes(q));
}

/**
 * Предварительный расчёт по предложениям валюты: без повторов, остановленных, неподтверждённых и чужих.
 * `income` и `expense` — null, если таких предложений нет; `sources` — [источник, число] по убыванию.
 */
export function previewFacts(drafts, code) {
  const items=drafts.filter(r=>r.currency===code&&!r.possible_duplicate&&!stopped(r)&&r.classification!=="unverified"&&r.payer!=="other"&&r.account_owner!=="other");
  const bySource=new Map();
  for (const r of items) bySource.set(r.source,(bySource.get(r.source)||0)+1);
  const total=kind=>{
    const selected=items.filter(r=>r.kind===kind);
    return selected.length ? selected.reduce((sum,r)=>sum+Number(r.amount),0) : null;
  };
  return {items, income:total("income"), expense:total("expense"), sources:[...bySource].sort((a,b)=>b[1]-a[1])};
}

/** Число из поля: без пробелов, первая запятая становится точкой. */
export const number = text => text.trim().replace(/\s/g,"").replace(",",".");

/**
 * Тело записи для `POST /{key}`. `typed` — значения формы: `fields` по видимым полям, `monthly`, `payer`, `owner`,
 * `separate`, `recipient`, `unlink`. `original` — «Не учитывать» и «В архив»: поля берутся из самой записи.
 * У ежемесячного плана дата погашения уходит в `payments` своего месяца, а день — в начало серии.
 */
export function entryPayload(record, typed, original) {
  const data = {...typed.fields};
  if (original) for (const k in data) data[k]=record[k]??(["target_amount","target_currency","settled"].includes(k)?null:"");
  const recurring=original ? record.repeat==="monthly" : typed.monthly;
  Object.assign(data, {
    payer:original ? record.payer||"self" : typed.payer,
    account_owner:original ? record.account_owner||"self" : typed.owner,
    repeat:recurring?"monthly":"once",separate:typed.separate,payments:{},
    recipient_code:original?"":typed.recipient,remove_link:!original&&typed.unlink
  });
  if(recurring){
    const key=data.day.slice(0,7);
    data.payments={...record.payments};
    if(data.settled) data.payments[key]=data.settled;
    else delete data.payments[key];
    data.settled=null;
    data.day=record.series_start||data.day;
  }
  return data;
}

/**
 * Страница `/suggestions` в состояние экрана `s`: прикреплённые суммы, слияние подтверждений одной операции
 * по `proof` и отметка возможных повторов по дню, валюте и сумме. Возвращает, был ли список пуст до страницы.
 */
export function foldSuggestions(s, r) {
  for (const [id,found] of Object.entries(r.attached||{})) {
    const kept=s.attached[id]??={others:[],evidence:[id]};
    kept.others.push(...found.others);kept.evidence.push(...found.evidence.slice(1));
  }
  const first=s.drafts.length===0;
  for (const item of r.items) {
    if (s.seen.has(item.id)) continue;
    const merged=item.proof&&s.drafts.find(d=>d.proof===item.proof);
    if(merged){
      merged.evidence.push(...item.evidence);
      merged.others.push(...item.others.filter(o=>o.id.split("-")[1]!==item.id.split("-")[1])); // цитаты из других писем
      for(const field of ["payer","account_owner"]) {
        if(merged[field]!==item[field]){
          merged[field]="unknown";
          merged.reason="У источников разные сведения об участниках. Проверьте их перед подтверждением.";
        }
      }
      if (item.merchant?.mixed||merged.merchant?.id!==item.merchant?.id||
          merged.merchant?.category!==item.merchant?.category||merged.payer!=="self"||merged.account_owner!=="self") {
        if (merged.rule) {delete merged.rule;delete merged.category;}
        merged.reason="В подтверждениях есть расхождения. Проверьте их по отдельности.";
      }
      s.seen.add(item.id);continue;
    }
    const key=[item.day,item.currency,Number(item.amount)].join("/");
    s.drafts.push({...item,possible_duplicate:item.possible_duplicate||s.signatures.has(key)||Boolean(item.twin)&&s.signatures.has(item.twin)});
    s.signatures.add(key);if(item.twin)s.signatures.add(item.twin);s.seen.add(item.id);
  }
  return first;
}

/** История «Баланса»: операции с прикреплёнными суммами и ещё не проведённые предложения, новые сверху. */
export function withCandidates(unified, drafts, attached) {
  const existing=new Set(unified.items.map(item=>item.id));
  const additions=(drafts||[]).filter(r=>!existing.has(r.id)).map(row=>({...row,origin:"candidate",movement_day:row.day}));
  return {...unified,items:[...unified.items.map(r=>({...r,...attached[r.id]})),...additions]
    .sort((a,b)=>b.movement_day.localeCompare(a.movement_day))};
}

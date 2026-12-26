import { staleText } from "../stale.js";
import {activity} from "./broker-activity.js";
/** Данные всех проектов. Результаты запросов и попытки у провайдеров считаются отдельно. */
import {api, box, button, h, number, span, stamp, sub, svg, tabs, tool, usd} from "../kit.js";

const ranges = [["24h","24 часа"],["7d","7 суток"],["30d","30 суток"]];
const pct = v => v == null ? "—" : v > 0 && v < 0.01 ? "<0,01 %" : number(+v.toFixed(2))+" %";
const ratio = (n, total) => total ? n*100/total : null;
const ms = n => n == null ? "—" : number(Math.round(n))+" мс";
const sum = list => list.reduce((s,n)=>s+n,0);
const colors = ["var(--accent)","var(--green)","#9865db","#e3a041","#398aa3","#ce679d","var(--muted)"];
import {chartGroup,plot,spark} from "./broker-plot.js";
let selected="24h", metric="calls";

function traffic(data,group) {
  const lines = ["requests","errors"].map(key=>data.series.map(p=>p[key]));
  const [requests,errors]=lines.map(sum);
  return box("bm-traffic",
    box("tile bm-card",box("row between wrap",
      box("row",sub("Запросы"),h("strong",{class:"bm-volume"},number(requests))),
      box("row",sub("Ошибки"),h("strong",{class:"bm-failed"},number(errors)))),
      plot(data,"Запросы и ошибки",[lines[0]],["var(--accent)"],number,group,[],lines[1])),
    box("tile bm-card",box("row between wrap",sub("Доля ошибок"),h("strong",{},pct(ratio(errors,requests)))),
      plot(data,"Доля ошибок",[lines[0].map((v,i)=>ratio(lines[1][i],v))],["var(--serious)"],pct,group)));
}

function attempts(data) {
  const a=data.attempts, prev=data.previous_attempts;
  const stat = (label,value,note) => box("bm-stat",sub(label),h("strong",{},value),sub(note));
  const delta = (value,base) => base>0 ? (value>=base?"+":"−")+pct(Math.abs(value-base)*100/base)+" к прошлому периоду" :
    "Сравнение недоступно";
  return box("tile bm-attempts",
    stat("Попытки",number(a.calls),delta(a.calls,prev.calls)),
    stat("Успешность",pct(a.success),number(a.err_n)+" ошибок попыток"),
    stat("Задержка p95",ms(a.p95_ms),"В среднем "+ms(a.avg_lat)),
    stat("Расходы API",usd(a.spend),delta(a.spend,prev.spend)),
    stat("Входящие токены",number(a.tin),number(a.tout)+" на выходе"),
    stat("Доля кэша",pct(a.cache_hit),number(a.cache_read)+" из кэша"));
}

function models(data,group) {
  const body=box("bm-model"), options=[["calls","Попытки"],["spend","Расходы"]];
  function draw(key) {
    metric=key;
    const {names,series} = data.models[key], value = key==="calls" ? number : usd;
    body.replaceChildren(box("row between wrap",h("h3",{},"По моделям"),tabs(options,key,draw)));
    if (!series.length) { body.append(sub(key==="calls" ? "Нет попыток за период" : "Нет списаний за период")); return; }
    const labels=series.map(line=>h("b",{},value(sum(line))));
    const samples={...data,series:data.models.buckets?.map(ts=>({ts})) ?? data.series};
    body.append(plot(samples,"Использование моделей",series,colors,value,group,labels),
      box("bm-legend",...names.map((label,i)=>box("row between",box("bm-key",
        svg("svg",{width:10,height:10,"aria-hidden":true},svg("circle",{cx:5,cy:5,r:5,fill:colors[i]})),
        span(label==="other"?"Остальные":label)),spark(series[i],colors[i]),labels[i]))));
  }
  draw(metric);
  return box("tile",body);
}

function operations(ctx,data) {
  const q=data.queue, states=q.by_status, providers=data.providers;
  const active=sum(providers.map(p=>p.total-p.disabled)), alive=sum(providers.map(p=>p.alive));
  const queue=box("tile bm-group",h("h3",{},"Очередь заданий"),
    box("bm-queue",...[["pending","Ожидают"],["running","В работе"],["done","Готово"],["error","С ошибкой"]]
      .map(([key,title])=>h("button",{type:"button",onclick:()=>journal(ctx,{type:"job",status:({done:"ok",error:"failed"})[key]||key})},
        h("strong",{},number(states[key]??0)),sub(title)))),
    sub("Весь журнал · за 24 ч с ошибкой "+number(q.failed_24h)),
    (q.stuck_pending||q.stuck_running) && span("Есть задания с долгим ожиданием или выполнением","tag warn"));
  const health=box("tile bm-group",box("row between wrap",h("h3",{},"Провайдеры"),span(number(alive)+" / "+number(active)+" ключей","tag")),
    sub("Активны / включены · попытки и ошибки за час"),
    providers.some(p=>p.errs_1h>=5 && p.errs_1h/p.calls_1h>=0.3) && span("Высокая доля ошибок за час","tag warn"),
    providers.some(p=>p.total>p.disabled && p.alive===0) && span("Есть провайдеры без доступных ключей","tag warn"),
    ...providers.map(p=>h("button",{class:"bm-line",type:"button",onclick:()=>ctx.open("broker","pool",{key:p.provider,provider:p.provider})},
      box("bm-name",h("b",{},p.provider),sub(number(p.calls_1h)+" попыток · "+number(p.errs_1h)+" ошибок"+(p.calls_1h ? " · "+pct(ratio(p.errs_1h,p.calls_1h)) : ""))),
      box("bm-name",span(p.alive+" / "+(p.total-p.disabled),p.dead?"warn":""),
        sub("Пауза "+p.cooling+" · сбой "+p.dead)))) ,
    !providers.length && sub("Нет данных о ключах"));
  const projects=box("tile bm-group",box("row between wrap",h("h3",{},"Топ проектов"),
    button("К проектам",()=>ctx.open("broker","broker-admin"),"text")),
    ...data.projects.map(p=>box("bm-line",box("bm-name",h("b",{},p.name),sub(number(p.calls)+" попыток")),h("b",{},usd(p.spend)))),
    !data.projects.length && sub("Нет попыток по проектам"));
  return box("bm-columns",box("stack",projects),box("stack",queue,health));
}

function journal(ctx,filters) {
  ctx.open("broker","broker-requests",{key:"overview",requestFilters:{range:"all",...filters}});
}

export function brokerOverview(ctx) {
  const body=box("bm-body"), picker=box("row"), time=sub("");
  let epoch=0, readAt=0;
  const expanded={};
  async function load(quiet=false) {
    const auto=quiet===true;
    const version=++epoch, period=selected;
    if(!auto) time.textContent="Обновление…";
    body.setAttribute("aria-busy","true");
    try {
      const data=await api("studio/broker/overview?period="+period);
      if (version!==epoch) return;
      if (!data?.series?.length || data.period!==period || data.series.some(p=>
          !Number.isInteger(p.requests)||!Number.isInteger(p.errors)||p.errors<0||p.errors>p.requests)) throw Error();
      if(auto && body.contains(document.activeElement)) return;
      const group=chartGroup();
      const micro=activity(data,group,expanded);
      body.replaceChildren(traffic(data,group),sub("Ошибка — итоговый сбой запроса. Доля от всех запросов за интервал. Время UTC, крайние интервалы неполные."),
        ...(micro?[micro]:[]),box("row between wrap",h("h2",{},"Попытки у провайдеров"),sub("Включая повторы")), box("bm-columns",models(data,group),attempts(data)), operations(ctx,data));
      readAt=Date.now();
      time.textContent="Все проекты · обновлено "+stamp(data.end);
    } catch {
      if(version!==epoch) return;
      if(auto){time.textContent=staleText(readAt)+" Повтор через минуту";return;}
      time.textContent="";
      body.replaceChildren(box("row between wrap",sub("Мониторинг Брокера временно недоступен."),
        button("Повторить",load,"plain")));
    } finally {if(version===epoch) body.removeAttribute("aria-busy");}
  }
  const choose = key => {
    selected=key;
    [...picker.querySelectorAll(".tabs button")].forEach((b,i)=>b.setAttribute("aria-pressed",String(ranges[i][0]===key)));
    void load();
  };
  picker.append(tabs(ranges,selected,choose),tool("Обновить мониторинг","refresh",load));
  const ready=load();
  const node=box("pad br bm",box("row between wrap",box("bm-name",h("h1",{},"Обзор Брокера"),time),picker),
    box("row between wrap bm-caption",h("h2",{class:"bm-subhead"},"Запросы клиентов"),button("Журнал ошибок",()=>journal(ctx,{status:"failed"}),"text","jobs")),body);
  const timer=setInterval(()=>{
    if(!node.isConnected) return clearInterval(timer);
    if(!document.hidden && node.getClientRects().length && !body.hasAttribute("aria-busy") &&
      !body.contains(document.activeElement) && !node.querySelector(".bm-plot:hover,.bm-micro:hover")) void load(true);
  },60000);
  return {node,ready};
}

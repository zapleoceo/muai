import { h } from "../dom.js";

const issues={
  config:"Нужно проверить ключ",portfolio:"Общий баланс недоступен",
  unified:"Торговый счёт недоступен",purchases:"Покупки не загружены",
  refunds:"Возвраты не загружены",authorizations:"Нет данных об авторизациях",
  partial:"Bybit отдаёт историю медленно, месяц прочитан не полностью. Сверьте его ещё раз, чтение продолжится с того же места",
  manual_snapshot:"Оставлен ваш остаток на эту дату"
};
const lists={transaction_log:"журнал счёта",deposit:"пополнения",withdrawal:"выводы",transfer:"переводы",
  convert:"конвертации",exchange:"обмены",funding_pay:"Bybit Pay · списания Funding"};
const states={unconfirmed:"Полнота не подтверждена, часть операций может отсутствовать",
  refused:"Bybit отказал в чтении",reading:"Ещё загружается",not_read:"Не загружалось"};
export function historyNotes(endpoints){
  if(!endpoints)return ["Полнота истории Bybit неизвестна."];
  if(endpoints.every(e=>e.state==="not_read"))return [];
  const names=state=>[...new Set(endpoints.filter(e=>e.state===state)
    .map(e=>e.endpoint.startsWith("execution:")?"сделки":lists[e.endpoint]||e.endpoint))];
  const notes=Object.keys(states).filter(s=>names(s).length).map(s=>states[s]+": "+names(s).join(", ")+".");
  const result=notes.length?notes:["История Bybit за период загрузки прочитана полностью."];
  if(endpoints.some(e=>e.endpoint==="funding_pay")) result.push("Bybit Pay: статус платежа и сумма в фиате сверяются отдельно.");
  return result;
}
export function bybitPanel({finance,month,status,refresh}){
  const button=(text,fn)=>h("button",{type:"button",class:"ghost",onclick:fn},text);
  const text=value=>h("p",{class:"fin-note"},value);
  const error=h("div",{role:"status",class:"fin-warning"});
  const panel=h("details",{class:"fin-card fin-bybit"},
    h("summary",{},h("strong",{},"Bybit · "),!status?"Нет связи с пультом":
      !status.configured?"Подключить":status.errors?.length?"Проверить загрузку":"Подключён"));
  if(!status)return panel;
  async function perform(fn){
    if(panel.hasAttribute("aria-busy"))return;
    panel.setAttribute("aria-busy","true");
    error.textContent="";
    try {await fn();}catch(e){error.textContent=e.message;}
    finally{panel.removeAttribute("aria-busy");}
  }
  function results(data){
    const c=data.counts||{};
    if(data.last_sync)panel.append(text("Последняя сверка · "+new Date(data.last_sync).toLocaleString("ru-RU")+
      ". Получено "+c.received+", новых "+c.added+", удержаний "+(c.hold||0)+" (не расход), ожидают "+c.pending+", отклонено "+c.declined+", пропущено "+c.ignored+"."));
    if(data.snapshot_saved)panel.append(text("Общий баланс Bybit в USD сохранён за сегодня."));
    if(data.scope==="unified")panel.append(text("Виден только торговый счёт. Общий баланс не изменён."));
    if(data.errors?.length)panel.append(text(data.errors.map(k=>issues[k]||"Не удалось получить данные").join(". ")));
  }
  if(status.configured){
    results(status);
    finance("/bybit/history").then(r=>r.endpoints,()=>null).then(e=>panel.append(...historyNotes(e).map(text)));
    panel.append(text("Обновить общий остаток на сегодня и получить завершённые операции карты за выбранный месяц. Записи попадут на проверку."),
      button("Сверить Bybit за "+month,()=>perform(async()=>{
        const report=await finance("/bybit/sync",{month});
        if(!panel.isConnected)return;
        await refresh();
        const latest=document.querySelector(".fin-bybit");
        if(latest)latest.open=true;
        if(!report.configured&&latest)latest.append(text("Проверьте подключение."));
      })));
  }else{
    const setup=h("div",{class:"fin-block"});
    const start=button("Получить открытый ключ",()=>perform(async()=>{
      const {public_key}=await finance("/bybit/prepare",{});
      const pub=h("textarea",{readOnly:true,rows:5,value:public_key,"aria-label":"Открытый RSA-ключ Веры"});
      const key=h("input",{type:"password",autocomplete:"off",spellcheck:false,placeholder:"API Key от Bybit","aria-label":"API Key от Bybit"});
      const copy=button("Скопировать",async()=>{
        try{await navigator.clipboard.writeText(public_key);copy.textContent="Скопировано";}
        catch{pub.focus();pub.select();copy.textContent="Нажмите Ctrl+C";}
      });
      const connect=button("Проверить и подключить",()=>perform(async()=>{
        const api_key=key.value.trim();
        if(!api_key)throw new Error("Введите API Key, выданный Bybit.");
        await finance("/bybit/connect",{api_key});
        key.value="";
        if(!panel.isConnected)return;
        await refresh();
        const latest=document.querySelector(".fin-bybit");
        if(latest)latest.open=true;
      }));
      setup.replaceChildren(text("1. Скопируйте открытый ключ Веры."),pub,copy,
        h("a",{href:"https://www.bybit.com/en/app/user/api-management",target:"_blank",rel:"noopener noreferrer"},"2. Открыть управление API Bybit ↗"),
        text("Create New Key → Self-generated API Keys. Вставьте открытый ключ и подтвердите на Bybit. Для сверки нужны чтение активов и истории карты."),
        text("3. Введите сюда только выданный API Key. Секретный ключ и коды входа не нужны."),key,connect);
    }));
    setup.append(text("Общий баланс и покупки по карте. Закрытый ключ хранится в Вере. Платежи и торговля не выполняются."),start);
    panel.append(setup);
  }
  panel.append(error);
  return panel;
}

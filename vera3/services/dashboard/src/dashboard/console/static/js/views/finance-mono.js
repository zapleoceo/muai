/** The two profiles share a view, never credentials or balances. */
import { h } from "../dom.js";

const note = value => h("p",{class:"fin-note"},value);
const row = (...kids) => h("div",{class:"fin-pair"},...kids);
const money = (x,c) => Number(x).toLocaleString("ru-RU",{maximumFractionDigits:2})+" "+c;
const when = ts => new Date(ts*1000).toLocaleString("ru-RU",{
  timeZone:"Asia/Ho_Chi_Minh",day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"
});

function account(a){
  const detail=h("details",{class:"fin-block"},
    h("summary",{},h("strong",{},a.account)," · "+a.currency+" · "+a.items.length+" за месяц"),
    row("Собственные средства · сейчас",money(a.net,a.currency)),
    row("Кредитный лимит",money(a.credit,a.currency)),
    note(!a.active?"Счёт больше не активен":!a.last?"Ожидаем первую выписку":
      "Проверено "+when(a.last)+" · с "+a.since+(a.complete?"":" · загружаем историю")),
    Number(a.credit)>0&&note("На графике вычтен текущий лимит. При изменении лимита история приблизительная."),
    !a.items.length&&note("За месяц записей пока нет."));
  let pos=0;
  const more=h("button",{type:"button",class:"ghost",onclick:next},"Показать ещё");
  function next(){
    more.remove();
    for(const tx of a.items.slice(pos,pos+50)){
      const kind=tx.hold?"В обработке":tx.transfer?"Перевод · сверить":Number(tx.amount)>0?"Зачисление":"Списание";
      detail.append(row(h("span",{},when(tx.at)," · "+kind),
        h("strong",{},(Number(tx.amount)>0?"+":"")+money(tx.amount,a.currency))));
    }
    pos+=50;
    if(pos<a.items.length)detail.append(more);
  }
  next();
  return detail;
}

function profile(p,today,finance,refresh) {
  const token=h("input",{type:"password",autoComplete:"off",spellcheck:false,placeholder:"X-Token",
    "aria-label":"Личный токен mono · "+p.title});
  const date=h("input",{type:"date",min:"2017-01-01",max:today,value:today.slice(0,4)+"-01-01",
    "aria-label":"Начало истории mono · "+p.title});
  const consent=h("input",{type:"checkbox"});
  const alert=h("p",{role:"status",class:"fin-warning"});
  const connect=h("button",{type:"button",class:"primary",onclick:async()=>{
    if(!consent.checked||!token.value.trim()||!date.value){
      alert.textContent="Нужны дата начала, согласие владельца и токен.";return;
    }
    connect.disabled=true;
    alert.textContent="Проверяем подключение…";
    try{
      await finance("/mono/connect",{owner:p.owner,since:date.value,token:token.value.trim(),consent:true});
      await refresh();
    }catch(err){alert.textContent=err.message;}
    finally{token.value="";connect.disabled=false;}
  }},p.connected?"Обновить подключение":"Подключить");
  return h("details",{class:"fin-block"},h("summary",{},h("strong",{},p.title+" · mono"),
    p.own&&p.owner!=="self"?" · ваши деньги":"",
    p.connected?" · "+p.accounts.length+" сч.":" · Подключить"),
    p.retry&&note("Проверка не завершена, повторим автоматически. При отзыве ключа обновите подключение."),
    p.profile&&note("Балансы на "+when(p.profile)+" по Вьетнаму. Карты одного счёта объединены."),
    ...p.accounts.map(account),
    h("details",{class:"fin-block",open:!p.connected},
      h("summary",{},p.connected?"Обновить токен или глубину истории":"Персональный доступ"),
      h("a",{href:"https://api.monobank.ua/",target:"_blank",rel:"noopener noreferrer"},"Получить токен в mono ↗"),
      note("Создайте ключ в своём профиле банка. Вставляйте его только сюда."),
      token,row("Выписки с",date),
      h("label",{},consent,p.owner==="mother"?" Мама разрешила доступ к своим счетам и выпискам":" Разрешаю читать мои счета и выписки"),
      connect,alert));
}

function archive(doc){
  return h("details",{class:"fin-block"},
    h("summary",{},h("strong",{},"Проценты по кредиту · "+doc.owner)," · за месяц "+doc.items.length),
    note("Частичная выписка "+doc.start+" — "+doc.end+" · всего "+doc.count+". Без остатка и проводок."),
    ...doc.items.map(t=>row(t.day+(t.possible_duplicate?" · возможно, уже в mono":""),money(t.amount,doc.currency))));
}

export function monoPanel({finance,month,today,refresh}){
  const body=h("div",{class:"fin-block"});
  const summary=h("summary",{},h("strong",{},"mono · Счета и выписки"));
  const panel=h("details",{class:"fin-card fin-mono"},summary,body);
  panel.ontoggle=async()=>{
    if(!panel.open){body.replaceChildren();return;}
    body.replaceChildren(note("Получаем список счетов…"));
    try{
      const data=await finance("/mono?month="+month);
      if(panel.open)body.replaceChildren(note("Операции за "+month+" · без автоматической записи доходов и расходов."),
        ...data.profiles.map(p=>profile(p,today,finance,refresh)),...data.extracts.map(archive));
    }catch(err){body.replaceChildren(note(err.message));}
  };
  return panel;
}

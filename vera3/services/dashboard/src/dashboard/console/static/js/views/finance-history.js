/** Группы рассчитываются в рамках одного защищённого просмотра. Клиент не посылает суммы или получателей в URL. */
import { h } from "../dom.js";

const box = (cls,...children)=>h("div",{class:"fin-"+cls},...children);
const button=(label,onclick,cls="ghost")=>h("button",{type:"button",class:cls,onclick},label);
const note=text=>h("p",{class:"fin-note"},text);
const label=(caption,field)=>h("label",{},h("span",{},caption),field);
const field=caption=>h("input",{maxLength:80,placeholder:caption,"aria-label":caption});
const check=()=>h("input",{type:"checkbox"});
const kinds={income:"Доход",expense:"Расход",refund:"Возврат",transfer:"Перевод",bill:"Счёт"};
const parties={self:"Я",other:"Другой",unknown:"Неизвестно"};
const money=new Intl.NumberFormat("ru-RU",{maximumFractionDigits:8});

// Add decimal strings exactly before formatting, even across a large group.
function totals(rows) {
  const sums=new Map();
  for(const {currency,amount} of rows){
    const [whole,part=""]=amount.split(".");
    const value=BigInt(whole)*100000000n+BigInt(part.padEnd(8,"0"));
    sums.set(currency,(sums.get(currency)||0n)+value);
  }
  return [...sums].map(([cur,n])=>{
    const fraction=(n%100000000n).toString().padStart(8,"0").replace(/0+$/,"");
    return money.format(n/100000000n)+(fraction?","+fraction:"")+" "+cur;
  }).join(" · ");
}

export function sourceCoverage(channels) {
  if(!channels?.length)return null;
  const total=channels.reduce((n,c)=>n+c.gaps,0);
  return h("details",{},h("summary",{},"Источники · "+channels.length+" · возможных пропусков "+total),
    ...channels.map(c=>box("block",h("strong",{},c.source),
      c.partial && note("Месяц прочитан не полностью, части операций может не быть. Повторите сверку за этот месяц."),
      (c.latest || !c.partial) && note(c.latest ? "Последнее распознанное событие · "+new Date(c.latest).toLocaleString("ru-RU",{timeZone:"Asia/Ho_Chi_Minh"})+" UTC+7" :
        "За выбранный месяц распознанных операций нет."),
      c.unfinished>0 && note("Обработка не завершена · "+c.unfinished),
      c.missing_amount>0 && note("Сумма не распознана · "+c.missing_amount),
      c.gaps>0 && c.unfinished==null && note("Возможных пропусков · "+c.gaps))),
    note("Считаются только разрешённые каналы. Фото и PDF без распознанного текста могут быть пропущены."));
}

function bankArchive(rows, extracts) {
  const files=extracts.filter(file=>file.items.length);
  if(!rows.length&&!files.length)return null;
  const list=box("block"), more=button("Показать ещё",()=>append());
  let shown=0;
  const status={bank:"Из банка",hold:"Удержание",transfer_hint:"Возможный перевод"};
  const signed=tx=>(tx.amount.startsWith("-")?"−":Number(tx.amount)>0?"+":"")+
    totals([{currency:tx.currency,amount:tx.amount.replace(/^[-+]/,"")}]);
  function append(){
    for(const tx of rows.slice(shown,shown+50)){
      const when=new Date(tx.at*1000).toLocaleString("ru-RU",{timeZone:"Asia/Ho_Chi_Minh",hour:"2-digit",minute:"2-digit"});
      list.append(box("pair",note(tx.day+" "+when+" · "+tx.account+" · "+status[tx.status]),h("strong",{},signed(tx))));
    }
    shown+=50;
    more.hidden=shown>=rows.length;
  }
  append();
  return box("card",h("h2",{},"Выписки mono · "+rows.length),
    note("Операции из банка. Здесь их можно посмотреть без повторного подтверждения; в суммы журнала они не добавляются."),list,more,
    ...files.map(file=>h("details",{},h("summary",{},"Присланная выписка · "+file.owner+" · "+file.items.length),
      note("Отдельный документ; совпадения с банковским архивом не суммируются."),
      ...file.items.map(tx=>box("pair",note(tx.day+(tx.possible_duplicate?" · Возможное совпадение":"")),
        h("strong",{},signed({...tx,currency:file.currency})))))));
}

export function historyView(data, actions) {
  const {items,month}=data;
  const heading=box("pair",h("h2",{},"Разобрать историю"),button("Назад",actions.back));
  const bank=bankArchive(data.archive||[],data.extracts||[]);
  if(!data.enabled)return box("overview",box("card",heading,h("strong",{},"Нет разрешённых источников"),
    note("Для разбора за "+month+" нужен разрешённый личный канал и конкретная учётная запись с финансовыми уведомлениями. Нужно разрешить конкретную пару в защищённой настройке сервера. Не отправляйте реквизиты в чат. Обычного подключения почты недостаточно."),
    note("Банковские выписки и ручной журнал доступны отдельно от разбора писем.")),bank);
  const groups=new Map();
  const selected=new Set();
  const controls=[];
  const needsConfirmation=r=>r.confirmation_required??(!r.posted||r.payer==="unknown"||r.account_owner==="unknown");
  const queue=items.filter(needsConfirmation);
  const labelName=field("Получатель или источник дохода");
  const category=field("Основная категория");
  const remember=check(), confirmed=check();
  const mode=h("select",{"aria-label":"Изменить группу"},
    ...Object.entries({classify:"Одна группа",join:"Объединить псевдонимы",split:"Отделить псевдоним",except:"Исправить одну запись"}).map(
      ([value,text])=>h("option",{value},text)));
  const summary=box("block"), review=box("block"), alert=h("div",{role:"alert",class:"fin-warning"});
  const picked=()=>items.filter(r=>selected.has(r.id));
  const paid=label("Подтверждаю факт операций и принадлежность счетов",confirmed);
  const future=label("Запомнить для будущих",remember);
  const form=box("card fin-form fin-group-form",h("h2",{},"Выбранные операции"),summary,
    label("Действие",mode),label("Короткое название и назначение",labelName),
    label("Категория",category),future,paid,button("Предварительный просмотр",preview,"primary"),review,alert);
  const reset=()=>{review.replaceChildren();alert.textContent="";};
  form.addEventListener("input",reset);
  mode.onchange=()=>{
    reset();future.hidden=mode.value==="except";
    if(future.hidden) remember.checked=false;
  };
  function change(rows,on) {
    const wasEmpty=!selected.size;
    for(const r of rows) if(on)selected.add(r.id);else selected.delete(r.id);
    const chosen=picked();
    if(wasEmpty&&on){
      labelName.value=rows[0].name;
      category.value=rows[0].category;
      mode.value=rows[0].reason?"except":"classify";
      mode.onchange();
    }
    for(const [input,members] of controls){
      const count=members.filter(r=>selected.has(r.id)).length;
      input.checked=count===members.length;input.indeterminate=count>0&&!input.checked;
    }
    form.hidden=!chosen.length;
    confirmed.checked=remember.checked=false;
    paid.hidden=chosen.every(r=>r.posted);
    summary.replaceChildren(note("Записей · "+chosen.length+" · "+totals(chosen)));
    reset();
  }
  function selector(rows,caption) {
    const input=check();
    controls.push([input,rows]);
    input.onchange=()=>change(rows,input.checked);
    return label(caption,input);
  }
  function preview(){
    reset();
    const rows=picked(), categoryValue=category.value.trim(), name=labelName.value.trim();
    if(rows.length>200){alert.textContent="За один раз можно выбрать до 200 операций.";return;}
    if(!rows.length||!categoryValue||!name){alert.textContent="Заполните название и категорию.";return;}
    if(!paid.hidden&&!confirmed.checked){alert.textContent="Сначала проверьте факт оплаты и принадлежность счёта.";return;}
    const payload={month,rev:data.rev,selection:Object.fromEntries(rows.map(r=>[r.id,r.stamp])),
      name,category:categoryValue,remember:remember.checked,action:mode.value,confirm_payments:confirmed.checked};
    const apply=button("Применить к выбранным",async()=>{
      apply.disabled=true;
      try{await actions.apply(payload);}catch(err){alert.textContent=err.message;apply.disabled=false;}
    },"primary");
    review.replaceChildren(h("strong",{},name+" · "+categoryValue),note(mode.selectedOptions[0].textContent+
      (payload.remember?" · также для будущих подтверждённых операций":" · без нового правила")),
      note("Изменится в журнале · "+rows.filter(r=>r.posted).length+" · добавится · "+rows.filter(r=>!r.posted).length),
      ...rows.map(r=>note(r.day+" · "+r.name+" → "+name+" · "+totals([r]))),apply);
  }
  const undo=button("Отменить изменение группы",async()=>{
    undo.disabled=true;
    try{await actions.undo(month,data.rev);}catch(err){undo.disabled=false;error.textContent=err.message;}
  });
  const error=h("div",{role:"alert",class:"fin-warning"});
  for(const item of items) {
    if(!groups.has(item.group))groups.set(item.group,[]);
    groups.get(item.group).push(item);
  }
  form.hidden=true;
  return box("overview",box("card",heading,box("pair",h("strong",{},month+" · операций "+items.length),
    h("strong",{"aria-live":"polite"},"Неразобрано · "+queue.length)),
    note("Включены финансовые записи разрешённых каналов. Ручные записи доступны в журнале. Суммы, валюта, дата и номер операции сохраняются."),
    sourceCoverage(actions.coverage),
    data.can_undo&&undo,error),
    bank,form,
    ...[...groups.values()].map((rows,index)=>{
      const r=rows[0],title=kinds[r.kind]||"Проверить тип";
      return box("card fin-group",
        box("pair",h("h2",{},r.name),h("strong",{},totals(rows))),
        note(title+" · "+rows.length+" оп. · плательщик "+parties[r.payer]+" · владелец счёта "+parties[r.account_owner]),
        note("Категория · "+(r.category||"выбрать вручную")),
        r.rule&&note("Правило · "+r.rule.name+" → "+r.rule.category),
        r.rule&&button("Не применять правило в будущем",async()=>{
          try { await actions.forget(r.id,month,data.rev); }catch(err){error.textContent=err.message;}
        }),
        r.alias&&note("Псевдоним объединён"),
        r.reason&&(needsConfirmation(r)?box("warning",r.reason):note((r.posted?"В журнале":"Подтверждено вами")+" · для правила: "+r.reason)),
        !r.reason&&selector(rows,"Выбрать группу "+(index+1)),
        ...rows.map(item=>box("pair",(!item.reason||item.posted)&&selector([item],"Выбрать "+item.day+" · "+item.source),
          note(item.name+" · "+item.day+" · "+totals([item])+" · "+(item.posted?"В журнале":item.confirmed?"Подтверждено вами":needsConfirmation(item)?"На проверку":"Не операция")),
          button("Сверить запись",()=>actions.open(item)))),
        (!r.reason||r.posted)&&button("К выбору",()=>{if(selected.size)form.scrollIntoView({block:"start"});else{
          error.textContent="Выберите хотя бы одну операцию.";error.scrollIntoView({block:"center"});}
        })
      );
    }));
}

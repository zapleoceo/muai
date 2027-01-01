/** Участки сцены по данным своих источников: число, состояние и последний след. */
import { utcMs } from "../format.js";
import { cardKey, cardsAt, cardView } from "./virtual-office-model.js";
import { ago } from "./virtual-office-people.js";
import { UNKNOWN } from "./virtual-office-state.js";

const IDLE = "пока без работы";
const count = value => Number.isInteger(value) && value >= 0 ? value : null;

/** Читает состояние `officeState` и ничего в нём не меняет. */
export function officeStations(s) {
  const {safeData,pending,nameOf}=s;

  function dispatcherView() {
    const d=safeData("agents")?.dispatcher;
    const call=s.calls.dispatch, receiptAt=d?.available?utcMs(d.last_result_at):null;
    // Только реальный ответ провайдера. Запрошенная модель и ошибка не доказывают портрет.
    const model=call && !call.failed && (receiptAt===null || call.at>=receiptAt)
      ? call.model : receiptAt!==null ? d.model_served : null;
    if (!d?.available) return {count:null,state:"unknown",word:UNKNOWN,model};
    return {count:count(d.queue),model,state:d.alive===true?"free":d.alive===false?"stuck":"unknown",
      word:d.alive===true?(d.queue?"разбирает":"на связи"):d.alive===false?"нет пульса":UNKNOWN};
  }

  /** Участки по данным своих источников. Неизвестное остаётся неизвестным, общей сводкой не подменяется. */
  function stationsAt(now) {
    const board=safeData("board"), held=id=>cardsAt(board,id), inbox=safeData("inbox");
    const finance=safeData("finance"), hub=safeData("hub");
    const signals=safeData("activity")?.stations, lead=signals?.pm, watch=signals?.watch, checked=signals?.check;
    // «Без работы» говорит только ответивший источник: молчание источника работу не исключает.
    const idle=key=>safeData(key)?IDLE:"";
    const own=(id,extra={})=>{
      const cards=held(id), call=s.calls[id==="check"?"otk":id];
      return {id,cards,count:board?cards.length:null,state:!board?"unknown":cards.length?"work":"free",
        model:call?.model,word:cards.length?"":call?ago(call.at,now):idle(id==="check"?"overview":"activity"),...extra};
    };
    const veraCall=s.calls.vera;
    const at={
      in:{id:"in",count:s.state.inbox,state:s.state.inbox===null?"unknown":s.state.inbox?"work":"free",
        word:s.state.inbox?"к разбору"+(inbox?.more?" (неполный подсчёт)":""):s.state.inbox===0?"всё разобрано":UNKNOWN,
        note:count(inbox?.waiting)===null?null:"Ждут решения: "+inbox.waiting+(inbox.more?"+":""),counts:inbox?.counts},
      dispatch:{id:"dispatch",...dispatcherView()}, pm:own("pm",leadView(lead,now)), queue:own("queue",{word:""}), check:own("check",checked?{word:checked.what+" "+ago(utcMs(checked.at),now)}:{}),
      ci:own("ci",{word:""}), release:own("release",{word:""}), deploy:own("deploy",{word:""}),
      done:{id:"done",cards:[],count:s.state.closed,state:s.state.closed===null?"unknown":"free",word:s.state.closed===null?"":"за сутки закрыто "+s.state.closed},
      offer:offersView(board), hold:own("hold",{word:""}), out:own("out",{word:""}),
      ask:own("ask",{word:""}),
      // Источника у полного прогона нет: зона говорит об этом прямо.
      full:{id:"full",cards:[],count:null,state:"unknown",word:"нет данных"},
      finance:own("finance",financeView(finance,now)),
      vera:own("vera",{...count(hub?.connected)===null||count(hub?.ok)===null?{}:{word:`подключений ${hub.ok} из ${hub.connected}`},
        model:veraCall && !veraCall.failed ? veraCall.model : null}),
      // Проблемные карточки чужие: сторож за ними следит, сам он не заблокирован.
      watch:own("watch",{state:board?"free":"unknown",word:watch?watch.what+" "+ago(utcMs(watch.at),now):idle("activity")}),
    };
    if (at.watch.count!==null) at.watch.note=at.watch.count?"под присмотром проблемных: "+at.watch.count:"проблемных карточек нет";
    const from={in:["inbox"],dispatch:["agents"],finance:["board","finance"],vera:["board","hub"],pm:["board","activity","overview"],
      watch:["board","activity"],check:["board","overview","activity"],
      offer:["board","activity"]};
    for (const id of Object.keys(at)) if (pending(...(from[id]??["board"]))) at[id]={id,cards:[],count:null,state:"loading",word:""};
    return at;
  }
  /** Выдача: предложение отправлено и ещё не принято. Карточка при этом стоит на своём месте. */
  function offersView(board) {
    if (!board || !safeData("activity")) return {id:"offer",cards:[],count:null,state:"unknown",word:""};
    const offered=new Set(s.offers), cards=board.items.filter(i=>offered.has(cardKey(i.room,i.task_id))).map(cardView);
    return {id:"offer",cards,count:cards.length,state:cards.length?"work":"free",word:cards.length?"ждут приёма":""};
  }
  /** Координацию ведёт сессия, которая раздаёт поручения: её имя, модель и время последнего. */
  function leadView(lead,now) {
    if (!lead) return {};
    const session=(safeData("agents")?.accounts??[]).flatMap(a=>a.sessions??[]).find(s=>s.session_name===lead.session);
    return {word:lead.what+" "+ago(utcMs(lead.at),now),note:nameOf(lead),...session?.model&&{model:session.model}};
  }
  /** Финансист работает по расписанию: его след — последний проход, а не карточка. */
  function financeView(finance,now) {
    if (finance?.available!==true) return {};
    const queue=count(finance.queue), at=Math.max(...[finance.daily,finance.nightly].map(v=>utcMs(v)??0));
    return {count:queue,state:finance.alive===false?"stuck":queue?"work":"free",...finance.model&&{model:finance.model},
      word:finance.alive===false?"давно не проверял":at?"проверил деньги "+ago(at,now):IDLE};
  }

  return {stationsAt};
}

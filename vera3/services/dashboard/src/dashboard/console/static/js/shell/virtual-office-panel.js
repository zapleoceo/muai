/** Панель под сценой: что выбрано, подробности участка, участника или числа и возврат фокуса. */
import { officeArrivals } from "./virtual-office-arrivals.js";
import { avatar } from "../portraits.js";
import { chart, personFacts, stationAvatar, stationFacts, stationName, wordOf } from "./virtual-office-details.js";
import { pulse as activityOf, linkOf, stateOf } from "./virtual-office-people.js";
import { FLOW, flowCards, inboxList } from "./virtual-office-flow.js";
import { PERSON, SOURCE, STATUS, when } from "./virtual-office-state.js";

// WINDOW задаёт переход «Открыть окно», PASSPORT выбирает сотрудника в каталоге агентов.
const WINDOW = {in:["office","inbox"], dispatch:["office","inbox"], pm:["office","tasks"], queue:["office","tasks",{group:"new"}],
  check:["office","tasks",{group:"check"}], release:["office","tasks",{group:"release"}], finance:["finance","finance"], vera:["vera","sources"],
  watch:["office","tasks",{group:"stuck"}], offer:["office","tasks",{group:"new"}], ci:["office","tasks",{group:"check"}],
  deploy:["office","tasks",{group:"release"}], done:["office","tasks",{group:"done"}], ask:["office","tasks",{group:"me"}],
  hold:["office","tasks",{group:"waiting"}], out:["office","tasks"]};
const PASSPORT = {dispatch:"dispatcher", pm:"pm", check:"otk", finance:"finance", vera:"coordinator"};
const NO_BOARD = "Неизвестно: доска задач сейчас недоступна.";

/** Выбор и показ панели. Что выбрано и куда вернуть фокус, хранит `officeState`. */
export function officePanel(s,{ctx,panel,closed,cells,floor,media}) {
  const {safeData,sourceState,nameOf,peopleSources}=s;

  const arrivals = officeArrivals(ctx, panel);
  function mark(id) {
    panel.root.closest(".vo-office")?.querySelector("[data-vo-control=events]")?.setAttribute("aria-expanded",String(id==="events"));
    for (const [key,{el}] of Object.entries(cells)) el.setAttribute("aria-expanded",String(key===id));
    for (const el of floor.querySelectorAll("[data-vo-station]")) el.setAttribute("aria-expanded",String(el.dataset.voStation===id));
    for (const el of floor.querySelectorAll(".vo-person")) el.setAttribute("aria-expanded",String(PERSON+el.dataset.voPerson===id));
  }
  function select(id,trigger=null) {
    if (s.selected===id && trigger) id=null;
    s.selected=id;
    if(trigger)s.returnTo=trigger;
    mark(id);
    closed.reset(); panel.hide(); arrivals.select(id); s.lastSeen=null;
    if(!id){s.returnTo?.focus();return;}
    if(id==="done")closed.load();
    renderPanel(Date.now());
    panel.focus();
    reveal(media.matches?"instant":"smooth");
    s.follow=loading();
  }
  const loading=()=>Object.values(s.stations??{}).some(at=>at.state==="loading");
  function reveal(behavior) {
    // Журнал и шаги обработки приходят после фокуса, под заголовком нужно место для списка.
    const start = innerWidth <= 1080 || s.selected === "in" || s.selected === "events";
    panel.root.scrollIntoView({block:start?"start":"nearest",behavior});
  }
  /** Полотно ещё загружается и растёт: выбранная панель под ним остаётся на экране. */
  function follow() {
    if(!s.selected||!s.follow)return;
    reveal("instant");
    s.follow=loading();
  }

  const sourceLine=(from,now)=>SOURCE[from]+" · "+(s.data[from]?when(s.data[from].at??s.data[from].readAt):"время неизвестно")+" · "+STATUS[sourceState(from,now)];
  function renderPanel(now) {
    if(!s.selected)return;
    if(s.selected==="events") return arrivals.events();
    if(FLOW[s.selected])renderFlow(s.selected,now);
    else if(s.selected.startsWith(PERSON))renderPerson(now);
    else renderStation(s.selected,now);
  }

  function renderStation(id,now) {
    const at=s.stations[id], call=s.calls[id==="check"?"otk":id], from=id==="in"?"inbox":id==="dispatch"?"agents":"board";
    const list=id==="in"?inboxList(safeData("inbox")):id==="done"?closed.view():{cards:at.cards??[],
      empty:id==="dispatch"?"Сообщения, которые ждут решения, лежат на участке «Вход».":!safeData("board")?NO_BOARD
        :id==="full"?"Источник не подключён."
        :id==="watch"?"Проблемных карточек нет.":"Карточек здесь сейчас нет."};
    panel.show(id,{...list, title:stationName(id), portrait:stationAvatar(id,at),
      word:[at.word,at.note].filter(Boolean).join(" · "), chart:chart(activityOf(call?.points,now)),
      facts:stationFacts(id,{now,call,model:at.model,dispatcher:id==="dispatch"&&safeData("agents")?.dispatcher,
        note:id==="finance"&&at.count!==null?"В очереди личного финансиста: "+at.count:null}),
      search:(list.cards?.length??0)>8, source:sourceLine(from,now), passport:PASSPORT[id]?()=>openPassport({agent:PASSPORT[id]}):null,
      jump:WINDOW[id]?()=>ctx.open(...WINDOW[id]):null});
  }
  const openPassport=target=>ctx.open("team","agents-live",{...target,routeKey:"agents-live"});

  /** Ушедший со сцены: его присутствие по-прежнему называет реестр. */
  const presenceOf=person=>safeData("overview")?.registrations.find(r=>r.reference===person.link?.reference)?.presence;
  function renderPerson(now) {
    const sources=peopleSources(now);
    const person=s.lastSeen=s.people.find(p=>PERSON+p.id===s.selected)??(s.lastSeen&&{...s.lastSeen,cards:[],gone:true,
      ...stateOf({cards:[],presence:presenceOf(s.lastSeen),sources})});
    if(!person){select(null);return;}
    const lost=person.gone&&sources!=="fresh";
    panel.show(s.selected,{
      title:person.name, portrait:avatar(person.face,person.model), word:wordOf(person,now,nameOf), chart:person.gone?null:chart(person.activity),
      facts:person.gone?[]:personFacts(person,{now,events:s.handed,link:linkOf(person,s.transfers),nameOf}), cards:person.cards,
      empty:lost?"Неизвестно: сведения об участнике сейчас недоступны.":person.gone?"Карточек участник больше не держит.":!safeData("board")?NO_BOARD:"Карточек сейчас нет.",
      source:"Задачи: "+STATUS[sourceState("board",now)]+" · сессии: "+STATUS[sources],
      passport:person.link?()=>openPassport(person.link):null,
    });
  }

  function renderFlow(id,now) {
    const {title,group}=FLOW[id], board=safeData("board");
    panel.show(id,{source:sourceLine("board",now),cards:flowCards(board,id),empty:board?"Таких карточек сейчас нет.":NO_BOARD,
      title,search:true,jump:()=>ctx.open("office","tasks",group&&{group})});
  }

  return {select,renderPanel,follow,arrivals};
}

/** Движение на сцене: места участков и столов, листы после новой доски или журнала, линии между столами. */
import { identity } from "../views/agents-participants.js";
import { cardKey, placesOf, seatOf } from "./virtual-office-model.js";
import { STATIONS, stationName } from "./virtual-office-details.js";
import { brief, linkOf } from "./virtual-office-people.js";
import { sayEvent } from "./virtual-office-words.js";
import { PERSON, short } from "./virtual-office-state.js";

/** Читает состояние `officeState`; сравнение досок и журнала держат `moveTracker` и `talkTracker`. */
export function officeMotion(s,{floor,news,air,moved,talked,links}) {
  const {safeData,sourceState,nameOf}=s;

  const seatName=(place,key)=>STATIONS[place]?stationName(place):(holderOf(place,key)?.name??"исполнитель");
  const holderOf=(place,key)=>s.people.find(p=>PERSON+identity(p.actor)===place)
    ??s.people.find(p=>p.cards.some(c=>cardKey(c.room,c.id)===key));
  /** Место на сцене. Участника, которого на ней нет, движение не выдумывает. */
  function nodeAt(place,key) {
    if (!place) return null;
    const seat=STATIONS[place]?place:PERSON+identity(holderOf(place,key)?.actor??{});
    return floor.querySelector(`[data-seat="${CSS.escape(seat)}"]`);
  }

  /** Новая доска показывает переходы карточек, журнал — обращения агентов друг к другу. */
  function animate(now) {
    const moves=sourceState("board",now)==="fresh"?moved.next(placesOf(safeData("board"))):[];
    const talks=safeData("activity")?talked.next(safeData("activity").items,now):[];
    const steps=[...moves.map(m=>({from:nodeAt(m.from),to:nodeAt(m.to,m.key),text:brief(m.title,4),
      line:`«${brief(m.title,8)}»: ${m.from?seatName(m.from)+" → ":"новая, "}${seatName(m.to,m.key)}`})),
    ...talks.map(e=>e.kind==="done"
      ? {from:nodeAt(seatOf(e.source)),to:nodeAt("release"),text:brief(e.title,4),line:`${sayEvent(e,nameOf)}: «${brief(e.title,8)}»`}
      : {from:nodeAt(seatOf(e.source)),to:nodeAt(seatOf(e.target)),talk:true,text:e.label,
        line:`${sayEvent(e,nameOf)}: «${brief(e.title,8)}»`})];
    if (!steps.length) return;
    news.textContent=short.format(now)+" · "+steps.slice(0,2).map(s=>s.line).join("; ")+(steps.length>2?`; ещё ${steps.length-2}`:"");
    air.play(steps);
  }

  function showLinks() {
    links.show(s.people.flatMap(person=>{
      const link=linkOf(person,s.transfers), mine=PERSON+identity(person.actor), other=link&&seatOf(link.other);
      const from=nodeAt(mine), to=nodeAt(other);
      return from&&to&&from!==to?[{key:[mine,other].sort().join(" "),from,to}]:[];
    }));
  }

  return {animate,showLinks};
}

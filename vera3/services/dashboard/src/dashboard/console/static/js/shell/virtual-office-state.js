/** Состояние виртуального офиса: всё, что меняется между ответами источников, и чтение его частей. */
import { identity } from "../views/agents-participants.js";
import { dataState, stationOf } from "./virtual-office-model.js";
import { actorLabel } from "./virtual-office-details.js";

const fmt = new Intl.DateTimeFormat("ru-RU",{dateStyle:"short",timeStyle:"medium"});
export const short = new Intl.DateTimeFormat("ru-RU",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
export const when = value => Number.isFinite(value) ? fmt.format(value) : "время неизвестно";
export const STATUS = {fresh:"обновлено", stale:"данные устарели", unknown:"нет данных", loading:"загружается"};
export const SOURCE = {board:"Задачи", inbox:"Входящие", agents:"Пульс", finance:"Очередь личного финансиста", hub:"Сводка Хаба"};
export const PERSON = "person:", UNKNOWN = "неизвестно";

/** Одно место для всего изменяемого: другие части сцены получают этот объект и своих переменных не держат. */
export function officeState() {
  const s={selected:null, returnTo:null, people:[], stations:{}, calls:{}, events:[], offers:[], handed:[], transfers:[], lastSeen:null,
    // Источник, который хотя бы раз ответил или сорвался. До этого на его месте заготовка, а не «неизвестно».
    settled:new Set(),
    data:{}, state:undefined, requestRun:0, busy:false, last:-Infinity, activeRequest:null, inboxRequest:null, unsub:null, retry:null,
    // Когда доска прочитана целиком. Правки соседних карточек это время не сдвигают.
    boardRead:-Infinity, first:null, opened:null};
  // Сцена впервые получила свои данные: чтения ниже неё ждут `first`.
  s.first=new Promise(done=>{s.opened=done;});

  s.pending=(...keys)=>keys.some(key=>!s.settled.has(key)&&!s.data[key]);
  s.sourceState=(key,now=Date.now())=>s.pending(key)?"loading":dataState(key,s.data[key],now);
  /** Устаревший, неполный или сорванный ответ не показывается как действующий. */
  s.safeData=key=>s.sourceState(key)==="fresh"?s.data[key].data:undefined;
  s.personOf=actor=>s.people.find(p=>identity(p.actor)===identity(actor));
  s.nameOf=actor=>stationOf(actor)?actorLabel(actor):s.personOf(actor)?.name??actorLabel(actor);
  /** Общая свежесть сведений о сессиях: самый слабый из трёх источников. */
  s.peopleSources=function peopleSources(now) {
    const states=["board","agents","overview"].map(k=>s.sourceState(k,now));
    return ["loading","unknown","stale"].find(st=>states.includes(st))??"fresh";
  };
  return s;
}

/** Чтение источников сцены: доска из хранилища, входящие отдельно, остальные с общей паузой между обновлениями. */
import { api } from "../api.js";
import { utcMs } from "../format.js";
<<<<<<< HEAD
import { scrollEnd } from "../scrolling.js";
import { hubData, overviewData, store } from "../store.js";
=======
import { hubData, deskOverviewData, store } from "../store.js";
>>>>>>> origin/claude/desk-lighter-20270101
import { inboxEntries } from "./virtual-office-flow.js";

// Источник старше двух минут считается неизвестным, поэтому перечитывается раньше.
const WAIT = 12_000, INBOX_WAIT = 15_000, BACKOFF = 15_000, REREAD = 60_000;
// Чуть меньше двух шагов таймера: иначе полное чтение доски приходилось бы на третий.
const BOARD_REREAD = 55_000;
// Первое открытие: по этим ответам сцена уже полна, остальное читается следом, но ждёт не дольше предела.
const FIRST = ["board", "agents", "overview"], FIRST_WAIT = 3_000;

function withDeadline(promise,wait=WAIT) {
  let timer;
  return Promise.race([promise,new Promise((_,reject)=> {
    timer=setTimeout(()=>reject(new Error("Нет ответа")),wait);
  })]).finally(()=>clearTimeout(timer));
}

/** Ответы, запросы в пути и отложенный повтор хранит `officeState`: по ним таймер сцены всё останавливает. */
export function officeReads(s,{shown,draw,settle,talked}) {
  const {data,settled}=s;
  function arrived(key) {
    settled.add(key);
    if (FIRST.every(name=>settled.has(name))) s.opened();
  }
  const afterFirst=read=>()=>s.first.then(read);

  function board(current) {
    if (current.denied) {
      delete data.board;
      settle();
    } else if (current.lost) {
      if(data.board)data.board.failed=true;
    // Сорвались только изменения: прочитанная доска верна на своё время, возраст покажет её отметка.
    } else if (current.ready) {
      data.board={data:{generated_at:current.meta?.generatedAt,done_day:current.meta?.doneDay,items:[...current.items.values()]},
        at:utcMs(current.meta?.generatedAt),readAt:current.at};
    }
    if (shown())draw();
  }

  function later() {
    if (s.retry!==null) return;
    s.retry=setTimeout(()=>{s.retry=null;refresh();},BACKOFF);
  }
  /** Сводка входящих читается отдельно: медленный ответ не держит ни сцену, ни следующее обновление. */
  async function readInbox(force) {
    if (s.inboxRequest&&!force) return;
    s.inboxRequest?.abort();
    const own=s.inboxRequest=new AbortController();
    try {
      const d=await withDeadline(api.inbox({decision:"undecided",cards:"0",brief:"1"},{signal:AbortSignal.any([own.signal,AbortSignal.timeout(INBOX_WAIT)])}),INBOX_WAIT);
      if(s.inboxRequest!==own)return;
      data.inbox={data:{undecided:d.counts?.undecided,pending:d.counts?.pending_undecided,waiting:d.counts?.waiting_decision,more:d.undecided_more===true,sla:d.sla,counts:d.counts,entries:inboxEntries(d.items)},readAt:Date.now()};
    }catch(error){
      if(s.inboxRequest!==own)return;
      if(error?.session){/* сессия закончилась: сцена прежняя, говорит плашка */}
      else if([401,403].includes(error?.status))delete data.inbox;
      else if(data.inbox)data.inbox.failed=true;
    }
    s.inboxRequest=null; settled.add("inbox");
    if(shown())draw();
  }
  async function refresh(force=false) {
    if (!shown()) {s.opened();return;}
    if(s.last<0)setTimeout(s.opened,FIRST_WAIT);
    if(!s.unsub)s.unsub=store.subscribe("tasks",board);
    if(!force && (s.busy || performance.now()-s.last<BACKOFF)){later();return;}
    const id=++s.requestRun, current=()=>id===s.requestRun;
    s.last=performance.now();s.busy=true; draw();
    readInbox(force);
    s.activeRequest?.abort();
    const controller=new AbortController();
    s.activeRequest=controller;
    const signal=AbortSignal.any([controller.signal, AbortSignal.timeout(WAIT)]);
    const reads=[
      ["agents",()=>api.deskAgents(signal)],
      ["overview",deskOverviewData],["activity",afterFirst(()=>api.agentActivity(signal))],
      ["finance",afterFirst(()=>api.financier(signal).then(r=>({available:r?.available,queue:r?.queue,alive:r?.alive,model:r?.model,daily:r?.last_daily_at,nightly:r?.last_nightly_at})))],
      ["hub",afterFirst(()=>hubData().then(r=>({connected:r?.connected,ok:r?.ok})))],
    ].filter(([key])=>!["finance","hub"].includes(key) || force || Date.now()-(data[key]?.readAt??0)>REREAD);
    const publish=()=>scrollEnd().then(()=>{if(current()&&shown())draw();});
    try {
      const cachedBoard=store.get("tasks");
      // Поток не сообщает о продлении аренды и не доказывает, что доска цела: раз в минуту она читается целиком,
      // сколько бы правок соседних карточек ни пришло за это время. Кнопка «Обновить» читает её сразу.
      const whole=cachedBoard.ready && (force || data.board?.failed || Date.now()-s.boardRead>=BOARD_REREAD);
      const started=Date.now();
      const readBoard=withDeadline(whole ? store.refresh("tasks") : store.current("tasks")).then(done=>{
        if (whole ? done===true : s.boardRead<0 && done.ready) s.boardRead=started;
      }).catch(()=>{
        if (current() && data.board) data.board.failed=true;
      }).then(()=>{if(current())arrived("board");publish();});
      await Promise.all([readBoard,...reads.map(async ([key,read])=>{
        try {
          const value=await withDeadline(read());
          if(!current())return;
          data[key]={data:value,at:utcMs(value?.generated_at),readAt:Date.now()};
        }catch(error){
          if(!current())return;
          if(error?.session){/* сессия закончилась: сцена прежняя, говорит плашка */}
          else if([401,403].includes(error?.status))delete data[key];
          else if(data[key])data[key].failed=true;
          if(key==="activity")talked.reset();
        }finally{
          if(current())arrived(key);
        }
        publish();
      })]);
    }finally{
      if(current()){s.busy=false;s.activeRequest=null;}
    }
  }

  /** Присутствие меняется чаще карточек: читаются только сессии, общая пауза между обновлениями не мешает. */
  async function presenceChanged() {
    if (!shown()) return;
    const read=async(key,load)=>{
      try {
        const value=await withDeadline(load());
        data[key]={data:value,at:utcMs(value?.generated_at),readAt:Date.now()};
      }catch{/* прежний ответ остаётся, его возраст видно на экране */}
    };
    await Promise.all([read("agents",()=>api.deskAgents(AbortSignal.timeout(WAIT))),read("overview",deskOverviewData)]);
    if (shown())draw();
  }

  return {refresh,presenceChanged};
}

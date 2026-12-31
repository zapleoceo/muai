/** Чтение источников сцены, пока она на экране: доска подпиской, остальные каждый своим чтением (visible.js). */
import { api } from "../api.js";
import { utcMs } from "../format.js";
import { scrollEnd } from "../scrolling.js";
import { deskOverviewData, hubData, store } from "../store.js";
import { onScreen, readShown, subscribeShown } from "../visible.js";
import { inboxEntries } from "./virtual-office-flow.js";

const WAIT = 12_000, INBOX_WAIT = 15_000, PAUSE = 15_000;
// Источник старше двух минут считается неизвестным, поэтому перечитывается раньше.
const EVERY = 60_000;
// Первое открытие: по этим ответам сцена уже полна, остальное читается следом, но ждёт не дольше предела.
const FIRST = ["board", "agents", "overview"], FIRST_WAIT = 3_000;

function withDeadline(promise,wait) {
  let timer;
  return Promise.race([promise,new Promise((_,reject)=> {
    timer=setTimeout(()=>reject(new Error("Нет ответа")),wait);
  })]).finally(()=>clearTimeout(timer));
}

const inboxSummary=async signal=>{
  const d=await api.inbox({decision:"undecided",cards:"0",brief:"1"},{signal});
  return {undecided:d.counts?.undecided,pending:d.counts?.pending_undecided,waiting:d.counts?.waiting_decision,more:d.undecided_more===true,sla:d.sla,counts:d.counts,entries:inboxEntries(d.items)};
};
const financeSummary=signal=>api.financier(signal).then(r=>({available:r?.available,queue:r?.queue,alive:r?.alive,model:r?.model,daily:r?.last_daily_at,nightly:r?.last_nightly_at}));

/** `content` — тело сцены: свёрнутое или закрытое оно ничего не читает. */
export function officeReads(s,{content,draw,settle,talked}) {
  const {data,settled}=s;
  const blocks=[];
  let visible=false;
  const publish=()=>scrollEnd().then(()=>{if(visible)draw();});
  function arrived(key) {
    settled.add(key);
    if (FIRST.every(name=>settled.has(name))) s.opened();
  }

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
    arrived("board");
    publish();
  }

  /** Одно чтение источника. При сбое остаётся прежний ответ, при отказе в доступе он убирается. */
  function source(key,load,{topics=[],wait=WAIT}={}) {
    blocks.push(readShown(content,async()=>{
      try {
        const value=await withDeadline(load(AbortSignal.timeout(wait)),wait);
        data[key]={data:value,at:key==="inbox"?undefined:utcMs(value?.generated_at),readAt:Date.now()};
        return true;
      } catch(error) {
        if(error?.session){/* сессия закончилась: сцена прежняя, говорит плашка */}
        else if([401,403].includes(error?.status))delete data[key];
        else if(data[key])data[key].failed=true;
        if(key==="activity")talked.reset();
        return false;
      } finally {
        arrived(key);
        publish();
      }
    },{topics,pause:PAUSE,every:EVERY}));
  }

  const stops=[
    onScreen(content,now=>{
      visible=now;
      if(!now)return settle();
      setTimeout(s.opened,FIRST_WAIT);
      draw();
    }),
    subscribeShown(content,"tasks",board),
  ];
  source("agents",signal=>api.deskAgents(signal),{topics:["presence","tasks"]});
  source("overview",deskOverviewData,{topics:["presence","tasks"]});
  source("inbox",inboxSummary,{topics:["inbox","tasks"],wait:INBOX_WAIT});
  void s.first.then(()=>{
    source("activity",signal=>api.agentActivity(signal),{topics:["tasks"]});
    source("finance",financeSummary);
    source("hub",()=>hubData().then(r=>({connected:r?.connected,ok:r?.ok})),{topics:["hub"]});
  });

  /** Кнопка «Обновить»: всё видимое сразу. */
  const refresh=()=>Promise.all([store.refresh("tasks"),...blocks.map(block=>block.refresh())]);
  return {refresh,shown:()=>visible,destroy:()=>{for(const stop of stops)stop();for(const block of blocks)block.stop();}};
}

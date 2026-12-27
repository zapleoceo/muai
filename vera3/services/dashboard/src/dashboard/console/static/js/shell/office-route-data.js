/** Одна классификация для чисел и открываемых списков. Очередь без держателя не доказывает работу. */
import { statusOf, executorName } from "../ui.js";
import { openCards, stationOf, zoneOf } from "./virtual-office-model.js";
import { utcMs } from "../format.js";

export function routeState(card) {
  if (card.route_state) return card.route_state; // anonymous aggregate, no personal details
  const stage=card.board_stage, group=statusOf(card).group;
  if (stage==="paused" || card.owner_signal==="deferred") return "wait";
  if (stage==="stuck" || !stage && group==="stuck") return "problem";
  if (["waiting","me","new"].includes(stage) || card.question_with || card.asks_owner ||
      group==="waiting" || card.state==="handoff_pending") return "wait";
  if (stage==="check" && card.holder && card.board_action?.availability==="reserved") return "work";
  return card.holder && (stage==="work" || group==="work") ? "work" : "wait";
}

function place(item) {
  const stage=item.board_stage;
  // Review describes past evidence, not a replacement for the authoritative board stage.
  if (stage==="release" || !stage && item.review==="passed") return "release";
  if (stage==="check" || !stage && item.review==="check") return "check";
  if (["outgoing","sender","outbound"].includes(item.holder?.agent)) return "send";
  const role=stationOf(item.holder);
  if (role && role!=="watch") return role;
  if (["finance","financier","финансист"].includes(item.responsible?.toLowerCase())) return "finance";
  if (item.board_action?.role==="Подготовка" || item.estimate_pending) return "pm";
  if (!item.holder) return "queue";
  if (item.holder.agent==="vera" && !item.holder.session) return "queue";
  return ["dev","dot","duet"].includes(zoneOf(item.holder)) ? "dev" : "queue";
}

export function responsible(item) {
  return item.holder?.passport?.name || (item.holder && executorName(item.holder)) ||
    item.board_action?.actor || item.assignee?.name || item.responsible || "Без исполнителя";
}

export function routeGroups(board) {
  const groups={dev:[],send:[],pm:[],check:[],finance:[],dispatch:[],release:[],queue:[],vera:[],questions:[],waiting:[]};
  if (!board) return null;
  for (const item of openCards(board)) {
    const role=place(item);
    // The owner board may contain private details. Only the server's public projection
    // permits names or links here; otherwise keep just the anonymous count and tone.
    const entry=item.public_route ? item : {route_state:routeState(item)};
    groups[role].push(entry);
    if (["waiting","me"].includes(item.board_stage)) groups.waiting.push(entry);
    if (item.public_route && (item.question_with || item.asks_owner)) groups.questions.push(item);
  }
  groups.development=[...groups.pm,...groups.dev];
  return groups;
}

export function routeSla(sla) {
  const {in_time_share:share,target_ms:ms,total}=sla??{};
  return {percent:Number.isFinite(share)&&share>=0&&share<=1&&total>0
    ? new Intl.NumberFormat("ru",{style:"percent",maximumFractionDigits:1}).format(share) : "—",
    target:ms>0 ? "за "+ms/1000+" с" : ""};
}

// В карте связей используем то же хранилище доски, что и на рабочем столе.
export function freshBoard(current) {
  if (!current?.ready || current.denied || current.lost) return;
  const at=utcMs(current.meta?.generatedAt)??current.at;
  if (!Number.isFinite(at) || Math.abs(Date.now()-at)>120000) return;
  return {items:[...current.items.values()],done_day:current.meta?.doneDay};
}

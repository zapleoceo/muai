/** «Проверка» ручного журнала: постраничное чтение предложений из личных источников и их очередь на сверку. */
import { line } from "./finance-entries.js";
import { emptyBook, foldSuggestions } from "./finance-figures.js";
import { sourceCoverage } from "./finance-history.js";
import { service } from "./finance-overview.js";
import { finance } from "./finance-request.js";
import { bold, btn, card, div, note, pair, title, visible } from "./finance-ui.js";
import { nested } from "./finance-unified.js";

/** Читает страницы `/suggestions`, пока экран на виду и не открыта правка; `seq` — поколение чтения экрана. */
export async function loadSources(s, act, seq){
  if (s.busy || !visible(s.page) || !s.data || s.editing || s.sourceError || (s.drafts && !s.next)) return;
  s.busy=true;
  try {
    do {
      const before=s.next||"";
      const r=await finance("/suggestions?"+new URLSearchParams({month:s.month,before}));
      if (seq!==s.generation) return;
      s.drafts ??= [];
      const first=foldSuggestions(s,r);
      if (before && before===r.next) throw new Error();
      s.next=r.next;
      if(!before) s.data.coverage=r.coverage||[];
      else for(const c of r.coverage||[]) {
        const prev=s.data.coverage.find(x=>x.source===c.source);
        if(prev) prev.latest ||= c.latest;
      }
      if (first && s.drafts.length && emptyBook(s.data)) s.code=s.drafts[0].currency;
      if (s.next && !before) act.repaint();
    } while (s.next && visible(s.page) && !s.editing);
  } catch {
    if (seq===s.generation) s.sourceError="Источники Веры недоступны. Повторите проверку.";
  } finally {
    if(seq===s.generation){s.busy=false;act.repaint();}
  }
}

export function review(s, act) {
  if (!s.drafts) return note(s.sourceError || "Ищем операции в личных источниках…");
  const open=s.drafts.filter(r=>r.needs_review!==false), quiet=s.drafts.filter(r=>r.needs_review===false&&!r.confirmed&&r.explained_by!=="owner_rule").length;
  const repeats=open.filter(r=>r.possible_duplicate).length;
  return card(pair(title("На проверку"),bold(String(open.length)+(s.next?" +":""))),
    !s.data.coverage?.length && note("Бюджет ждёт списка разрешённых личных источников."),
    note("Предложения во всех валютах. В журнал они попадут только после подтверждения. До этого суммы не влияют на остатки."),
    repeats>0 && note("Из них возможных повторов · "+repeats+". Сверьте совпадения перед подтверждением."),
    sourceCoverage(s.data.coverage),
    !s.drafts.length && s.data.coverage?.length>0 && note(s.next?"Обработана часть месяца.":"Новых предложений за месяц нет."),
    quiet>0 && note("Отказы и предложения решения не требуют · "+quiet+". Они видны в «Истории»."),
    ...open.map(r=>div("draft",line(s,act,r,true),note(r.preview),r.reason&&note(r.reason),
      r.evidence?.length>1&&bold("Объединено подтверждений · "+r.evidence.length),
      r.monthly_hint&&note("Возможный ежемесячный платёж"),r.possible_duplicate&&div("warning","Возможный повтор"),
      btn("Проверить",()=>act.edit(r,true),"ghost"),...nested(r,o=>act.edit(o,true)))),
    s.sourceError && div("warning",s.sourceError),
    s.next && !s.sourceError && note("Проверяем более ранние сообщения…"),
    !s.data.coverage?.length && note("Доступен ручной журнал."),
    service(s));
}

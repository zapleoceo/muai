import { h } from "../dom.js";
import { when } from "../format.js";
import { button, tool } from "../kit.js";
import { staleText } from "../stale.js";
import { store } from "../store.js";
import { promptComparison } from "./prompt-comparison.js";

function sourceLink(source) {
  if (!/^#[A-Za-z0-9_.:-]{1,320}$/.test(source)) return source;
  const label=source.replace(/^#task:main:/,"Задача · ").replace(/^#inbox:/,"Входящее №");
  return h("a",{href:source},label);
}

const EARLY = "Пока рано судить";
const isShare = v => typeof v==="number" && Number.isFinite(v) && v>=0 && v<=1;
// The server has already rounded the share to whole percents.
const percent = v => Math.round(v*100)+"%";

function daysText(days) {
  const shown=String(days).replace(".",",");
  if (!Number.isInteger(days)) return shown+" дня";
  const one=days%10, ten=days%100;
  if (one===1 && ten!==11) return shown+" день";
  return shown+(one>=2 && one<=4 && (ten<12 || ten>14) ? " дня" : " дней");
}

/** Measured, too little data (the server sends null for both shares), or unusable. */
function metric(value) {
  if (!value || typeof value!=="object") return undefined;
  if (isShare(value.before) && isShare(value.after)) return value;
  return value.before===null && value.after===null ? null : undefined;
}

/** Plain words for an accepted change. null hides the line: not accepted, or no usable answer. */
export function effectText(item) {
  if (item?.status!=="accepted" || !item.effect || typeof item.effect!=="object") return null;
  const {days}=item.effect, asked=metric(item.effect.questions), returned=metric(item.effect.rejections);
  if (asked===undefined || returned===undefined || typeof days!=="number" || !Number.isFinite(days) || days<0)
    return null;
  if (!asked || !returned || days===0) return EARLY;
  return "Вопросов вам: было "+percent(asked.before)+", стало "+percent(asked.after)+
    ". Возвратов с проверки: было "+percent(returned.before)+", стало "+percent(returned.after)+
    ". Сравнение за "+daysText(days);
}

export function proposalsView(root) {
  const title = "Предложения правил";
  const count = h("span",{class:"pp-count"});
  const notice = h("p",{role:"status",class:"pp-notice"},"Загрузка…");
  const reload = tool("Обновить","refresh",()=>refresh({force:true}));
  const body = h("div",{class:"pp-body"});
  const done = h("section",{class:"pp-accepted","aria-label":"Принятые правки",hidden:true});
  root.replaceChildren(h("div",{class:"page pp-page"},
    h("div",{class:"pp-header"},h("h1",{},title), count, reload),notice,body,done));
  let sequence=0, sending=false, selected, items=[], timer, acceptedSeq=0, readAt=0, stale=false;

  // Optional: without the answer or the field the screen stays as it was, with no error.
  async function loadAccepted(force) {
    const seq=++acceptedSeq;
    let data;
    try { data=await store.promptAccepted(force); } catch { return; }
    if (seq!==acceptedSeq) return;
    const rows=(Array.isArray(data?.items) ? data.items : [])
      .map(item=>({item,text:effectText(item)})).filter(row=>row.text);
    done.hidden=!rows.length;
    done.replaceChildren(...(rows.length ? [h("h2",{},"Принятые правки"),
      h("ul",{},...rows.map(({item,text})=>h("li",{},
        h("b",{},String(item.label ?? item.key ?? "")),
        item.decided_at ? h("small",{},when(item.decided_at)) : "",
        h("p",{class:"pp-effect","data-early":text===EARLY ? "true" : null},text))))] : []));
  }
  const drafts = new Map(), conflicts = new Set();
  const idOf = p=>String(p.id);
  const current = ()=>items.find(p=>idOf(p)===selected);

  async function refresh({force=false}={}) {
    if (sending) return;
    loadAccepted(force);
    const seq=++sequence;
    try {
      const data=await store.promptProposals(force);
      if (seq!==sequence || sending) return;
      readAt=Date.now();
      if (stale) {notice.textContent="";stale=false;}
      const next=data.items.filter(p=>p.status==="pending");
      // Re-rendering an active form on an unrelated poll would destroy the caret.
      if (!force && body.childElementCount && JSON.stringify(next)===JSON.stringify(items)) return;
      for (const [id,draft] of drafts) {
        const item=next.find(p=>idOf(p)===id);
        if (!item || item.before!==draft.item.before || item.after!==draft.item.after) conflicts.add(id);
      }
      items=next;
      notice.textContent="";
      render();
    } catch (err) {
      if (seq===sequence) {
        stale=true;
        notice.dataset.result="error";
        notice.textContent=(readAt ? staleText(readAt)+" " : "")+"Не удалось обновить предложения. "+err.message;
      }
    }
  }

  function render() {
    clearTimeout(timer);
    count.textContent=String(items.length);
    const choices=[...items];
    for (const [id,draft] of drafts) if (!items.some(p=>idOf(p)===id)) choices.push(draft.item);
    if (!choices.length) {
      selected=null;
      body.replaceChildren(h("p",{class:"pp-empty"},"Нет предложений на проверку"));
      return;
    }
    if (!choices.some(p=>idOf(p)===selected)) selected=idOf(choices[0]);
    const id=selected, draft=drafts.get(id), live=current(), item=draft?.item || live;
    const conflict=conflicts.has(id);
    const picker=h("select",{"aria-label":"Выбрать предложение",onchange:e=>{
      selected=e.target.value; notice.textContent=""; render();
    }},...choices.map((p,index)=>h("option",{value:idOf(p)},(index+1)+". "+p.label+" · "+when(p.created_at)+
      (conflicts.has(idOf(p)) ? " · конфликт" : p.stale===true ? " · устарело" : drafts.has(idOf(p)) ? " · черновик" : ""))));
    picker.value=id;
    const outdated=(conflict ? item : live)?.stale===true;
    const evidence=item.evidence || [];
    const info=h("section",{class:"pp-context"},
      choices.length===1 && h("h2",{},item.label),h("small",{},when(item.created_at)," · ",item.key),
      outdated && h("p",{class:"pp-stale",role:"status"},
        "Устарело: инструкция изменилась после создания предложения. Принять его нельзя, можно только отклонить."),
      h("p",{},item.reason || "Причина не указана"),
      evidence.length ? h("details",{}, h("summary",{},"Источники · "+evidence.length),
        h("ul",{},...evidence.map(source=>h("li",{},sourceLink(source))))) : h("small",{},"Источники не указаны"));
    const input=h("textarea",{rows:6,value:draft?.text ?? item.after,readOnly:conflict,
      "aria-label":"Новый текст",spellcheck:false});
    const preview=h("div",{},promptComparison(item.before,input.value));
    const accept=button(draft ? "Применить правку" : "Принять",()=>decide("accept"),"primary","check");
    const reject=button("Отклонить",()=>decide("reject"),"plain");
    const edit=button(draft ? "Отменить правку" : "Редактировать",()=>{
      if (draft) drafts.delete(id);
      else drafts.set(id,{item,text:item.after});
      render();
      if (!draft) body.querySelector("textarea").focus();
    },"plain",draft ? "" : "edit");
    function check() {
      accept.disabled=sending || conflict || outdated || !input.value.trim() || input.value===item.before;
      edit.disabled=sending || outdated;
    }
    check();
    input.oninput=()=>{
      draft.text=input.value;
      clearTimeout(timer);
      accept.disabled=true;
      timer=setTimeout(()=>{preview.replaceChildren(promptComparison(item.before,draft.text));check();},120);
    };
    async function decide(action) {
      const latest=current();
      if (sending || conflict || latest?.id!==item.id ||
        (action==="accept" && (latest.stale===true || accept.disabled))) return;
      sending=true;
      stale=false;
      ++sequence;
      const buttons=[reload,picker,input,accept,edit,reject];
      let redraw=false;
      buttons.forEach(el=>{el.disabled=true;});
      notice.dataset.result="sending";
      notice.textContent=action==="accept" ? "Применение…" : "Отклонение…";
      try {
        const result=await store.decidePrompt(id,action==="accept" && draft ? {action,text:input.value} : {action});
        if (!(action==="accept" ? ["accepted","applied"] : ["rejected"]).includes(result.status))
          throw Error("Сервер не подтвердил решение. Обновите список.");
        items=items.filter(p=>idOf(p)!==id);
        drafts.delete(id); conflicts.delete(id);
        notice.dataset.result="ok";
        notice.textContent=item.label+(action==="accept" ? " · Изменения применены" : " · Предложение отклонено");
        redraw=true;
        if (action==="accept") loadAccepted(true);
      } catch(err) {
        if (err.status===409) {
          conflicts.add(id);
          drafts.set(id,{item,text:input.value});
          notice.textContent="";
          redraw=true;
        } else {
          notice.dataset.result="error";
          notice.textContent=err.message;
        }
      } finally {
        sending=false;
        buttons.forEach(el=>{el.disabled=false;});
        check();
        if (redraw) render();
      }
    }
    const actions=conflict ? h("div",{class:"pp-conflict",role:"alert"},
      h("p",{},"Версия изменилась или решение уже обрабатывается. Скопируйте текст перед закрытием черновика."),
      button("Выделить текст",()=>{input.focus();input.select();},"plain"),
      button("Закрыть черновик и обновить",()=>{
        drafts.delete(id); conflicts.delete(id);
        items=items.filter(p=>idOf(p)!==id);
        render(); refresh({force:true});
      },"plain")) : h("div",{class:"pp-actions"},reject,edit,accept);
    body.replaceChildren(choices.length>1 ? picker : "", info,
      draft ? h("label",{class:"pp-input"},"Новый текст",input) : "", preview,actions);
  }
  refresh();
  return {refresh};
}

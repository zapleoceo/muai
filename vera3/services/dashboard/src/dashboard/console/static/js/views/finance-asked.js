/** Пункты «Вопросы» и «Предложения» Финансиста: панель вопросов и что меняется после ответа владельца. */
import { feedState, presets } from "./finance-feed.js";
import { questionsPanel } from "./finance-questions.js";
import { finance } from "./finance-request.js";

export const ASKED=["questions","proposals"];

/** Открытая панель лежит в `s.panel`, число её строк — в `s.shown`: по ним меню догоняет сервер. */
export function questionsView(s, act){
  s.shown=null;
  s.panel=questionsPanel({finance,presets,proposals:s.primary==="proposals",
    onShown:count=>{s.shown=count;if(s.menu&&s.menu[s.primary]!=null&&s.menu[s.primary]!==count) act.recount(s.month);},
    onAnswered:()=>{
      act.recount(s.month);
      feedState(finance).then(state=>{s.feedOn=state;});
      // Экран не перерисовывается: под вопросом остаётся ответ «Записано». Историю покажет переход на неё.
      finance("/overview").then(answer=>{s.unified=answer;s.calendar?.view.reload();},()=>{s.staleOverview=true;});
    }});
  return s.panel;
}
